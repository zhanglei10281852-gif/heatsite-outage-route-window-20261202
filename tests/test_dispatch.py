from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from heatsite.model import DomainError
from heatsite.service import Station
from support import StationTests


class DispatchTests(StationTests):
    def test_shared_trunk_admits_only_attainable_amount_for_whole_window(self):
        self.reserve("e", start=5, end=20, requested=7)
        suggestion = self.station.query("quote", self.demand("west", 2, 18))
        west = suggestion["options"][0]
        self.assertEqual(west["available"], 3)
        self.assertEqual(west["binding"]["resource"], "pipe/main")
        self.assertEqual(west["binding"]["time"], 5)
        self.assertEqual(west["binding"]["commitments"], ["e"])
        booking = self.reserve("w", zone="west", end=18)
        self.assertEqual(booking["amount"], 3)
        self.assertEqual(booking["requested"], 6)
        self.reserve("n", zone="north", plant="buffer", requested=6)
        self.assertEqual(len(self.station.query("calendar", {})), 3)

    def test_temperature_bounds_and_route_loss_are_used_for_each_choice(self):
        self.plant("geo",2,2,temp=[692,710])
        geo, = self.station.query("quote", self.demand("west", 2, 15))["options"]
        self.assertEqual(geo["delivery_temperature"], [667,685])
        self.assertEqual(geo["decision"], "temperature")
        plans = self.station.query("quote", self.demand("east", 2, 15))
        self.assertEqual(plans["suggestion"], "buffer")
        self.assertEqual(next(o for o in plans["options"] if o["plant"]=="geo")["decision"], "temperature")
        self.assertEqual([r["id"] for r in self.station.query("calendar", {})], [])

    def test_district_overlap_ends_exactly_when_next_window_starts(self):
        self.reserve("early", end=10)
        decline = self.station.query("quote", self.demand("east", 9, 15))
        self.assertEqual(decline["decision"], "overlap")
        self.assertEqual(decline["conflict"]["id"], "early")
        second = self.reserve("late", start=10, end=15, plant="buffer")
        self.assertEqual(second["plant"], "buffer")
        self.assertEqual(second["start"], 10)

    def test_cancellation_does_not_release_active_transfer_or_physical_route(self):
        self.reserve("east-a")
        change = self.begin("east-a", "T")
        self.failure("active-transfer", "cancel", 2, {"booking":"east-a"})
        self.selector("east",2,3,"geo",command=change["commands"][0]["id"],result="executed")
        self.failure("physical-supply", "cancel", 4, {"booking":"east-a"})
        view = self.station.query("district", {"district":"east"})
        self.assertEqual(view["supply_state"], "delivering")
        self.assertEqual(view["intervals"][0]["booking"], "east-a")

    def test_cancelled_unused_booking_frees_only_its_own_allocation(self):
        self.reserve("to-cancel",requested=8)
        before = self.station.query("quote",self.demand("west",2,17))
        self.assertEqual(before["options"][0]["available"],2)
        result = self.receive("cancel",2,{"booking":"to-cancel"})
        self.assertEqual(result["state"],"cancelled")
        after = self.station.query("quote",self.demand("west",2,17))
        self.assertEqual(after["options"][0]["available"],8)
        self.assertEqual(self.station.query("calendar",{})[0]["state"],"cancelled")
        self.assertEqual(self.station.query("trace",{"kind":"booking","id":"to-cancel"})["booking"]["state"],"cancelled")

    def test_concurrent_reservation_cannot_allocate_shared_spare_twice(self):
        barrier = Barrier(2)
        demands = [("first","west"),("second","east")]

        def submit(job):
            name, district = job
            with Station.opened(self.path) as service:
                barrier.wait(timeout=4)
                try:
                    return service.submit({"id":name,"kind":"reserve","now":2,"body":{
                        "booking":name,"plant":"geo",
                        "demand":self.demand(district,2,16,8,8)}})["result"]["value"]["amount"]
                except DomainError as problem:
                    return problem.code

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(submit, demands))
        self.assertCountEqual(results, [8,"cannot-reserve"])
        self.assertEqual(sum(b["amount"] for b in self.station.query("calendar",{})),8)

    def test_expired_physical_load_holds_capacity_until_real_isolation(self):
        self.serve_east(end=10)
        self.receive("tick",10,{})
        spot = self.station.query("quote",self.demand("west",10,17))
        self.assertEqual(spot["options"][0]["available"],4)
        desk = self.station.query("handoff",{"districts":["east"],"lookahead":12})
        self.assertIn("physical-overrun",[i["kind"] for i in desk["districts"][0]["attention"]])
        isolation = self.receive("isolate",10,{"district":"east","transfer":"end"})
        self.assertEqual(isolation["state"],"closing")
        still = self.station.query("quote",self.demand("west",10,17))
        self.assertEqual(still["options"][0]["available"],4)
        self.selector("east",3,11,command=isolation["commands"][0]["id"],result="executed")
        free = self.station.query("quote",self.demand("west",11,17))
        self.assertEqual(free["options"][0]["available"],8)
        route = self.station.query("district",{"district":"east"})["intervals"][0]
        self.assertEqual(route["end"],11)
        self.assertIsNotNone(route["closed_by"])
        self.assertTrue(self.station.query("check",{})["ok"])

    def test_opening_expired_uncertain_command_holds_capacity(self):
        self.reserve("short", end=6, requested=7)
        transfer = self.begin("short","opening")
        self.receive("tick",6,{})
        state = self.station.query("transfer",{"transfer":transfer["id"]})
        self.assertEqual(state["reason"],"command-timeout")
        self.assertEqual(self.station.query("quote",self.demand("west",6,14))["options"][0]["available"],3)
        reading = self.selector("east",2,7)
        self.receive("recover",7,{"transfer":"opening","observation":reading["packet"]["id"],"action":"abandon"})
        self.assertEqual(self.station.query("quote",self.demand("west",7,14))["options"][0]["available"],8)

