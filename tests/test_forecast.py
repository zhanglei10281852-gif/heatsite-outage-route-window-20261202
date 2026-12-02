from support import StationTests


class CapacityBoardTests(StationTests):
    def test_risk_keeps_plant_capacity_and_shared_pipe_distinct(self):
        self.reserve("east-a",start=4,end=14,requested=7)
        self.reserve("west-a",zone="west",start=6,end=10,requested=4)
        self.plant("geo",2,3,capacity=[8,10],temp=[698,720])
        result = self.station.query("forecast",{"window":[3,15],"plant":"geo"})
        self.assertEqual([v["window"] for v in result["segments"]],[[3,4],[4,6],[6,10],[10,14],[14,15]])
        overlap = result["segments"][2]
        source = overlap["sources"][0]
        self.assertEqual(source["resource"],"plant/geo")
        self.assertEqual(source["decision"],"may-exceed")
        self.assertEqual(source["reserve"],[0,0])
        common = next(item for item in overlap["pipes"] if item["resource"]=="pipe/main")
        self.assertEqual(common["decision"],"fits")
        self.assertEqual(common["load"],10)
        self.assertEqual(source["temperature_risk"][0]["booking"],"west-a")
        self.assertEqual(source["temperature_risk"][0]["decision"],"may-be-below")

    def test_windows_are_candidates_without_creating_new_commitments(self):
        self.reserve("east-a",start=5,end=14,requested=7)
        options = self.station.query("windows",{
            "district":"west","span":[2,20],"duration":3,"power":8,"minimum":4,"temperature":680
        })
        self.assertEqual([v["window"] for v in options["choices"]],[[2,5],[14,17],[17,20]])
        self.assertEqual([v["id"] for v in self.station.query("calendar",{})],["east-a"])

    def test_unknown_actuation_is_carried_beyond_nominal_window(self):
        self.reserve("short",end=6)
        self.begin("short","not-yet")
        self.receive("tick",6,{})
        data = self.station.query("forecast",{"window":[6,8],"plant":"geo"})
        held = data["segments"][0]["sources"][0]["participants"][0]
        self.assertEqual(held["kind"],"unresolved-command")
        self.assertEqual(held["booking"],"short")
        observed = self.selector("east",2,7)
        self.receive("recover",7,{"transfer":"not-yet","observation":observed["packet"]["id"],"action":"abandon"})
        data = self.station.query("forecast",{"window":[7,8],"plant":"geo"})
        self.assertEqual(data["segments"][0]["sources"][0]["participants"],[])

    def test_missing_source_facts_do_not_invent_usable_capacity(self):
        self.packet("probe-g",2,2,{"state":"down"},kind="link")
        report = self.station.query("forecast",{"window":[2,5],"plant":"geo"})
        plant = report["segments"][0]["sources"][0]
        self.assertEqual(plant["decision"],"unknown")
        self.assertIsNone(plant["reserve"])
        self.assertEqual(plant["heat_evidence"]["code"],"offline")
        self.assertTrue(report["uncertain_beyond_current_observation"])

