from heatsite.model import DomainError
from support import StationTests


class MeterTests(StationTests):
    def test_confirmed_heat_and_later_selector_gap_have_distinct_signatures(self):
        self.serve_east()
        self.meter_window()
        original = self.sign("confirmed")
        self.assertEqual(original["body"]["energy"],[38,42])
        self.assertEqual(original["body"]["loss"],[1,9])
        self.assertEqual(original["body"]["thermal"]["decision"],"met")
        self.assertEqual(original["revision"],1)
        self.packet("sel-east",4,14,{"state":"down"},kind="link",now=23,ref="late-link")
        report = self.station.query("energy",self.span)
        self.assertEqual(report["decision"],"unassigned")
        self.assertEqual(report["route"]["code"],"selector-link")
        self.failure("format","sign",23,{"receipt":"missing-why",**self.span})
        corrected = self.sign("gap",23,reason="补到断链证据")
        self.assertEqual(corrected["body"]["energy"],None)
        self.assertEqual(corrected["revision"],2)
        old = self.station.query("receipt",{"receipt":"confirmed"})
        self.assertEqual(old,original)
        trace = self.station.query("trace",{"kind":"receipt","id":"gap"})
        self.assertEqual([v["id"] for v in trace["chain"]],["confirmed","gap"])
        self.assertTrue(any(v["ref"]=="late-link" for v in trace["observations"]))
        statement = self.station.query("statement",{"window":[10,20]})["districts"][0]
        self.assertEqual(statement["covered_ticks"],0)
        self.assertEqual(statement["ticks_by_state"],{"unassigned":10})

    def test_different_meter_loss_states_are_not_reported_as_zero_heat(self):
        self.serve_east()
        self.meter_window(sent=49,received=38)
        ambiguous = self.station.query("energy",self.span)
        self.assertEqual(ambiguous["decision"],"loss-uncertain")
        self.assertEqual(ambiguous["loss"],[7,15])
        self.assertIsNone(ambiguous["energy"])
        self.failure("loss-uncertain","sign",22,{"receipt":"over",**self.span})

    def test_missing_endpoint_can_be_supplied_by_late_sample_in_same_boot(self):
        self.serve_east()
        self.selector("east",3,10,"geo")
        self.meter("s",1,10,100)
        self.meter("r",1,10,200)
        self.meter("s",2,20,145)
        self.receive("tick",22,{})
        self.span={"booking":"east-a","window":[10,20]}
        first = self.station.query("energy",self.span)
        self.assertEqual(first["receipt"]["evidence"]["code"],"meter-anchor")
        self.assertEqual(first["decision"],"awaiting-meter")
        self.meter("r",3,20,240,now=23,ref="late-right")
        new = self.sign("right-catchup",23)
        self.assertEqual(new["body"]["decision"],"confirmed")
        self.assertIn("late-right",new["body"]["receipt"]["evidence"]["refs"])

    def test_cumulative_values_cannot_be_subtracted_across_boots(self):
        self.serve_east()
        self.selector("east",3,10,"geo")
        self.meter("s",1,10,100)
        self.meter("r",1,10,100)
        self.boot("m-east-r",15,boot=2)
        self.meter("s",2,20,145)
        self.meter("r",1,20,140,boot=2)
        view = self.station.query("energy",{"booking":"east-a","window":[10,20]})
        self.assertEqual(view["supply"]["amount"],[43,47])
        self.assertEqual(view["receipt"]["evidence"]["code"],"meter-reboot")
        self.assertEqual(view["decision"],"awaiting-meter")

    def test_readings_of_received_more_than_possible_supply_are_conflict(self):
        self.serve_east()
        self.meter_window(sent=30,received=38)
        result = self.station.query("energy",self.span)
        self.assertEqual(result["decision"],"conflict")
        self.assertIsNone(result["energy"])
        self.assertIsNone(result["loss"])

    def test_heat_measurement_and_temperature_service_have_separate_truth(self):
        self.serve_east()
        self.meter_window()
        self.plant("geo",2,16,temp=[660,665],now=23,ref="cooler")
        signed = self.sign("cold-claim",23)
        self.assertEqual(signed["body"]["decision"],"confirmed")
        self.assertEqual(signed["body"]["thermal"]["decision"],"below")
        self.assertEqual(signed["body"]["thermal"]["evidence"]["refs"],["cooler"])
        traced = self.station.query("trace",{"kind":"receipt","id":"cold-claim","limit":1})
        self.assertTrue(traced["truncated"])
        self.assertGreater(traced["total_observation_refs"],1)

    def test_partial_contract_ends_are_explicitly_unbilled(self):
        self.reserve("active",start=6,end=17)
        self.receive("tick",20,{})
        statement = self.station.query("statement",{"window":[0,20],"district":"east"})["districts"][0]
        self.assertEqual([p["window"] for p in statement["periods"]],[[6,10],[10,17]])
        self.assertEqual(statement["ticks_by_state"],{"outside-standard-cell":11})
        self.assertIsNone(statement["energy"])

    def test_sign_does_not_write_before_waiting_period_or_overwrite(self):
        self.serve_east()
        self.meter_window()
        self.sign()
        self.failure("receipt-exists","sign",22,{"receipt":"first",**self.span,"reason":"重复"})
        self.failure("unchanged","sign",22,{"receipt":"next",**self.span,"reason":"内容相同"})
        self.failure("cell","sign",23,{"receipt":"narrow","booking":"east-a","window":[11,19]})
        self.assertEqual(len(self.station.query("receipts",{"booking":"east-a"})),1)

    def test_late_counter_disagreeing_with_neighbor_is_rejected_transactionally(self):
        self.serve_east()
        self.meter_window()
        with self.assertRaises(DomainError) as problem:
            self.meter("s",2,15,180,now=23)
        self.assertEqual(problem.exception.code,"counter-order")
        self.assertEqual(self.station.query("station",{})["now"],22)
        self.meter("s",2,15,123,now=23,ref="correct-late")
        report = self.station.query("energy",self.span)
        self.assertIn("correct-late",report["supply"]["evidence"]["refs"])
        self.assertEqual(report["supply"]["amount"],[43,47])

