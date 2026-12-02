from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
import contextlib
import io
import json
import unittest

from heatsite.cli import main, decode, exercise
from heatsite.model import DomainError
from heatsite.service import Station
from support import CONFIGURATION, StationTests


class DeskTests(StationTests):
    def test_case_cannot_close_until_recovery_and_new_actual_position(self):
        self.reserve("east-a")
        self.begin("east-a","switch")
        self.receive("tick",6,{})
        item = self.receive("open-case",6,{"case":"issue","district":"east","category":"selector"})
        self.assertEqual(item["opened_context"]["flag"],"transfer-pending")
        assignee = self.receive("assign-case",6,{"case":"issue","operator":"lin"})
        self.assertEqual(assignee["assigned"],"lin")
        self.failure("case-assignee","assign-case",6,{"case":"issue","operator":"li"})
        self.receive("assign-case",6,{"case":"issue","operator":"li","previous":"lin"})
        self.failure("case-owner","note-case",6,{"case":"issue","operator":"lin","note":"旁路巡查"})
        noted = self.receive("note-case",6,{"case":"issue","operator":"li","note":"等待现场回证"})
        self.assertEqual(noted["operator"],"li")
        self.failure("case-unresolved","close-case",6,{"case":"issue","operator":"li"})
        self.selector("east",2,7,ref="verified-isolated")
        recovered = self.receive("recover",7,{"transfer":"switch","observation":"verified-isolated","action":"abandon"})
        self.assertEqual(recovered["state"],"abandoned")
        closed = self.receive("close-case",7,{"case":"issue","operator":"li"})
        self.assertEqual(closed["closed_context"]["flag"],"position-proved")
        case = self.station.query("case",{"case":"issue"})
        self.assertEqual(case["notes"][0]["note"],"等待现场回证")
        self.assertEqual(self.station.query("cases",{}),[])
        self.assertEqual(self.station.query("cases",{"state":"closed"})[0]["id"],"issue")

    def test_old_accounting_receipt_cannot_close_case_after_correction(self):
        self.serve_east()
        self.meter_window()
        self.sign("issued")
        self.packet("sel-east",4,14,{"state":"down"},kind="link",now=23)
        self.sign("checked",23,reason="掉线证据")
        opened = self.receive("open-case",23,{"case":"A","district":"east","category":"accounting","related":"issued"})
        self.assertEqual(opened["opened_context"]["receipt"],"checked")
        self.assertEqual(opened["opened_context"]["revision"],2)
        self.receive("assign-case",23,{"case":"A","operator":"lin"})
        self.failure("case-unresolved","close-case",23,{"case":"A","operator":"lin"})
        self.assertEqual(self.station.query("case",{"case":"A"})["current"]["flag"],"account-disputed")

    def test_delivery_case_changes_when_operator_begins_live_supply(self):
        self.reserve("east-a",requested=8)
        desk = self.station.query("handoff",{"districts":["east"]})
        self.assertEqual(desk["districts"][0]["attention"][0]["kind"],"booking-not-delivering")
        self.assertEqual(next(p for p in desk["plants"] if p["plant"]=="geo")["guaranteed_headroom"],4)
        self.receive("open-case",2,{"case":"T","district":"east","related":"east-a","category":"delivery"})
        self.receive("assign-case",2,{"case":"T","operator":"lin"})
        self.failure("case-unresolved","close-case",2,{"case":"T","operator":"lin"})
        change = self.begin("east-a","supply")
        self.selector("east",2,3,"geo",command=change["commands"][0]["id"],result="executed")
        self.assertEqual(self.station.query("case",{"case":"T"})["current"]["flag"],"delivery-proved")
        item = self.receive("close-case",3,{"case":"T","operator":"lin"})
        self.assertEqual(item["state"],"closed")

    def test_diagnostic_signals_preserve_link_range_and_sequence_gaps(self):
        self.packet("sel-east",2,3,{"state":"down"},kind="link",ref="cut")
        self.packet("sel-east",4,6,{"state":"up"},kind="link",ref="back")
        self.selector("east",6,8,ref="reconnected")
        report = self.station.query("signals",{"device":"sel-east","window":[2,9],"kind":"link","limit":1})
        span = report["segments"][0]
        self.assertEqual(span["window"],[2,9])
        self.assertEqual([gap["seq"] for gap in span["missing_sequences"]],[[3,4],[5,6]])
        self.assertEqual(span["links"][1],{"window":[3,6],"state":"down","ref":"cut"})
        self.assertTrue(span["truncated"])
        self.assertEqual(span["records"][0]["id"],"cut")
        self.assertEqual(self.station.query("device",{"device":"sel-east"})["observation"]["id"],"reconnected")

    def test_batch_rolls_back_prior_actions_and_clock_on_failure(self):
        good = {"id":"advance","kind":"tick","now":5,"body":{}}
        bad = {"id":"wrong","kind":"reserve","now":6,"body":{"booking":"invalid"}}
        with self.assertRaises(DomainError) as error:
            self.station.submit_many([good,bad])
        self.assertEqual(error.exception.code,"format")
        self.assertEqual(self.station.query("station",{})["now"],1)
        self.assertFalse(self.station.submit(good)["duplicate"])
        self.assertEqual(self.station.query("station",{})["now"],5)
        with self.assertRaises(DomainError) as duplicate:
            self.station.submit({**good,"now":6})
        self.assertEqual(duplicate.exception.code,"operation-conflict")

    def test_reconnect_does_not_promote_pre_disconnect_reading(self):
        self.packet("probe-g",2,2,{"state":"down"},kind="link")
        self.packet("probe-g",4,5,{"state":"up"},kind="link")
        status = self.station.query("device",{"device":"probe-g"})
        self.assertEqual(status["evidence"]["code"],"reconnect-unproved")
        self.plant("geo",3,4,now=5)
        self.assertEqual(self.station.query("device",{"device":"probe-g"})["evidence"]["code"],"reconnect-unproved")
        self.plant("geo",5,6)
        self.assertTrue(self.station.query("device",{"device":"probe-g"})["evidence"]["ok"])


class InterfaceTests(unittest.TestCase):
    def test_configuration_validation_rejects_duplicates_and_wrong_device_roles(self):
        config = json.loads(CONFIGURATION.read_text(encoding="utf-8"))
        with TemporaryDirectory() as folder:
            path = Path(folder) / "new.db"
            mismatch = deepcopy(config)
            mismatch["devices"][-1]["role"] = "selector"
            with self.assertRaises(DomainError) as error:
                Station.install(path,mismatch)
            self.assertEqual(error.exception.code,"device")
            self.assertFalse(path.exists())
            duplicate = deepcopy(config)
            duplicate["routes"] += duplicate["routes"][:1]
            with self.assertRaises(DomainError) as error:
                Station.install(path,duplicate)
            self.assertEqual(error.exception.code,"route")
            Station.install(path,config)
            with self.assertRaises(DomainError) as error:
                Station.install(path,config,tick=9)
            self.assertEqual(error.exception.code,"already-initialized")
            with Station.opened(path) as station:
                self.assertEqual(station.query("station",{})["now"],0)

    def test_cli_reports_structured_errors_and_stable_success_exit(self):
        with TemporaryDirectory() as folder:
            db = str(Path(folder) / "station.sqlite3")
            with contextlib.redirect_stdout(io.StringIO()) as stdout:
                code = main(["--db",db,"--compact","init",str(CONFIGURATION)])
            self.assertEqual(code,0)
            self.assertEqual(json.loads(stdout.getvalue())["site"],"river-demo")
            with contextlib.redirect_stderr(io.StringIO()) as stderr:
                code = main(["--db",db,"submit",str(Path(folder)/"missing.json")])
            self.assertEqual(code,2)
            self.assertEqual(json.loads(stderr.getvalue())["error"],"missing-file")
            with contextlib.redirect_stdout(io.StringIO()) as stdout:
                code = main(["--db",db,"query","check"])
            self.assertEqual(code,0)
            self.assertTrue(json.loads(stdout.getvalue())["ok"])

    def test_json_rejects_duplicate_fields_instead_of_silently_accepting_latest(self):
        with self.assertRaises(DomainError) as problem:
            decode('{"body":{},"body":{"actual":true}}')
        self.assertEqual(problem.exception.code,"format")
        with self.assertRaises(DomainError) as problem:
            decode('{"temperature":NaN}')
        self.assertEqual(problem.exception.code,"format")

    def test_exercise_does_not_fabricate_results_for_expected_failure(self):
        config = json.loads(CONFIGURATION.read_text(encoding="utf-8"))
        spec = {"configuration":config,"sequence":[
            {"operation":{"id":"ready","kind":"tick","now":1,"body":{}}},
            {"operation":{"id":"bad","kind":"cancel","now":2,"body":{"booking":"x"}},"error":"unknown-booking"},
            {"query":"station"},
        ]}
        checked = exercise(spec)
        self.assertEqual(checked["scenario"][1]["expected_error"],"unknown-booking")
        self.assertEqual(checked["scenario"][2]["now"],1)
        spec["sequence"][0]["error"]="format"
        with self.assertRaises(DomainError) as problem:
            exercise(spec)
        self.assertEqual(problem.exception.code,"scenario-expectation")



class MaintenanceExerciseTests(unittest.TestCase):
    def test_maintenance_exercise_reaches_restored_state(self):
        spec = json.loads((CONFIGURATION.parent / "maintenance.json").read_text(encoding="utf-8"))
        checked = exercise(spec)
        scenario = checked["scenario"]
        self.assertEqual(scenario[-1]["ok"], True)
        maintenance = scenario[-5]["maintenance"]
        self.assertEqual(maintenance["state"], "restored")
        statement = scenario[-6]["districts"][0]
        promised = statement["commitments"][0]
        self.assertEqual(promised["promised"]["route"], "geo-east-1")
        self.assertTrue(promised["planned_switch"])
        self.assertEqual(promised["actual_switches"], ["geo-east-bypass"])
        permit = scenario[-4]["permit"]
        self.assertEqual(permit["state"], "closed")
        self.assertFalse(permit["valid"])
        routes = scenario[-2]["routes"]
        self.assertIn("geo-east-bypass", [r["id"] for r in routes])
        self.assertFalse(any(r["retired"] for r in routes))
