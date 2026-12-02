from heatsite.service import Station
from support import StationTests


class ControlTests(StationTests):
    def test_closing_proof_rechecks_source_before_opening(self):
        self.serve_east(end=10)
        self.reserve("east-b",start=10,end=30,plant="buffer",now=4)
        first = self.begin("east-b","switch",now=10)
        close = first["commands"][0]["id"]
        self.assertEqual(first["state"],"closing")
        self.assertIsNone(first["commands"][0]["target"])
        accepted = self.selector("east",3,11,command=close,result="accepted")
        self.assertEqual(accepted["transfer"]["state"],"closing")
        self.assertEqual(self.station.query("district",{"district":"east"})["selector"]["observation"]["id"],"east-open")
        self.plant("buffer",2,12,state="stopped")
        shut = self.selector("east",4,13,command=close,result="executed")
        self.assertEqual(shut["transfer"]["state"],"blocked")
        self.assertEqual(shut["transfer"]["reason"],"plant-stopped")
        self.assertEqual(len(shut["transfer"]["commands"]),1)
        self.assertEqual(self.station.query("district",{"district":"east"})["intervals"][-1]["end"],13)
        self.assertEqual(self.station.query("commands",{}),[])
        self.plant("buffer",3,14)
        restart = self.receive("recover",14,{"transfer":"switch","observation":shut["packet"]["id"],"action":"continue"})
        self.assertEqual(restart["state"],"opening")
        self.assertEqual(restart["commands"][-1]["target"],"buffer")
        opened = self.selector("east",5,15,"buffer",command=restart["commands"][-1]["id"],result="executed")
        self.assertEqual(opened["transfer"]["state"],"complete")
        self.assertEqual([r["plant"] for r in self.station.query("district",{"district":"east"})["intervals"]],
                         ["geo","buffer"])
        self.assertTrue(self.station.query("check",{})["ok"])

    def test_late_command_execution_requires_explicit_operator_reconciliation(self):
        self.reserve("east-a")
        change = self.begin("east-a","switch")
        key = change["commands"][0]["id"]
        late = self.selector("east",2,4,"geo",now=6,command=key,result="executed",ref="late-pos")
        self.assertEqual(late["transfer"]["state"],"blocked")
        self.assertEqual(late["transfer"]["reason"],"command-timeout")
        self.assertEqual(self.station.query("district",{"district":"east"})["supply_state"],"unassigned")
        self.failure("unsafe-abandon","recover",6,{"transfer":"switch","observation":"late-pos","action":"abandon"})
        final = self.receive("recover",6,{"transfer":"switch","observation":"late-pos","action":"continue"})
        self.assertEqual(final["state"],"complete")
        self.assertEqual(self.station.query("district",{"district":"east"})["intervals"][0]["start"],4)

    def test_reboot_invalidates_old_pending_and_new_command_uses_new_epoch(self):
        self.reserve("east-a")
        previous = self.begin("east-a","switch")["commands"][0]
        reset = self.boot("sel-east",3,boot=2)
        self.assertEqual(reset["interrupted"],[previous["id"]])
        self.assertEqual(self.station.query("device",{"device":"sel-east"})["evidence"]["code"],"stale")
        self.failure("stale","recover",3,{"transfer":"switch","observation":"not-a-proof","action":"continue"})
        live = self.selector("east",1,4,boot=2,ref="new-pos")
        self.assertEqual(live["packet"]["boot"],2)
        current = self.receive("recover",4,{"transfer":"switch","observation":"new-pos","action":"continue"})
        key = current["commands"][-1]
        self.assertEqual(key["boot"],2)
        self.assertNotEqual(previous["id"],key["id"])
        completed = self.selector("east",2,5,"geo",boot=2,command=key["id"],result="executed")
        self.assertEqual(completed["transfer"]["state"],"complete")
        self.assertEqual(completed["transfer"]["commands"][0]["state"],"unknown")

    def test_rejected_direction_requires_manual_position_check(self):
        self.reserve("east-a")
        command = self.begin("east-a","T")["commands"][0]
        first = self.selector("east",2,3,command=command["id"],result="rejected",ref="rejection")
        self.assertEqual(first["transfer"]["reason"],"device-rejected")
        self.assertEqual(first["transfer"]["commands"][0]["state"],"rejected")
        recovery = self.receive("recover",4,{"transfer":"T","observation":"rejection","action":"abandon"})
        self.assertEqual(recovery["state"],"abandoned")
        self.assertEqual(self.station.query("commands",{}),[])

    def test_request_from_other_device_cannot_claim_command(self):
        self.reserve("east-a")
        command = self.begin("east-a","T")["commands"][0]
        packet = {"device":"sel-west","generation":1,"boot":1,"seq":2,"captured":3,"kind":"observation",
                  "values":{"position":"geo","settled":True,"command":command["id"],"result":"executed"}}
        self.failure("command-context","packet",3,packet)
        self.assertEqual(len(self.station.query("commands",{"device":"sel-east"})),1)
        self.assertEqual(self.station.query("device",{"device":"sel-west"})["observation"]["seq"],1)

    def test_transfer_persists_after_restart_and_replays_only_once(self):
        self.reserve("east-a")
        command = self.begin("east-a","T")["commands"][0]
        report = {"id":"final","kind":"packet","now":3,"body":{
            "device":"sel-east","generation":1,"boot":1,"seq":2,"captured":3,"kind":"observation",
            "values":{"position":"geo","settled":True,"command":command["id"],"result":"executed"}}}
        with Station.opened(self.path) as other:
            first = other.submit(report)
            self.assertFalse(first["duplicate"])
        second = self.station.submit(report)
        self.assertTrue(second["duplicate"])
        self.assertEqual(first["result"],second["result"])
        history = self.station.query("history",{"subject":"T"})
        self.assertEqual([e["kind"] for e in history].count("transfer-complete"),1)
        self.assertEqual(second["result"]["value"]["transfer"]["proof"],["final"])

    def test_unexpected_position_ends_observed_interval_without_implicit_assignment(self):
        self.serve_east()
        self.selector("east",3,7,"buffer",ref="manual-move")
        view = self.station.query("district",{"district":"east"})
        self.assertEqual(view["intervals"][-1]["end"],7)
        self.assertEqual(view["intervals"][-1]["closed_by"],"manual-move")
        self.assertEqual(view["supply_state"],"unassigned")
        self.assertTrue(self.station.query("check",{})["ok"])

