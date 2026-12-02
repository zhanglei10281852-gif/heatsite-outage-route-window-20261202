from heatsite.model import DomainError
from heatsite.service import Station
from support import StationTests


class MaintenanceHelpers(StationTests):
    """管段检修测试的公共操作。"""

    def add_pipe(self, key, capacity=8, now=2):
        return self.receive("pipe", now, {"pipe": {"id": key, "capacity": capacity}})

    def add_route(self, route, now=2):
        return self.receive("route", now, {"route": route})

    def bypass(self):
        self.add_pipe("spur")
        self.add_route({"id": "geo-east-bypass", "plant": "geo", "district": "east",
                        "pipes": ["spur", "e"], "loss": 18, "capacity": 8})

    def reserve_on(self, key, route, zone="east", start=2, end=20, now=2):
        return self.receive("reserve", now, {
            "booking": key, "route": route,
            "demand": self.demand(zone, start, end)})

    def serve_on(self, route="geo-east-1", key="east-a", end=20, token=None, now=2):
        self.reserve_on(key, route, end=end, now=now)
        change = self.receive("transfer", now, {"booking": key, "transfer": f"{key}-run"})
        return self.selector("east", 2, now + 1, token or route,
                             command=change["commands"][0]["id"], result="executed",
                             ref=f"{key}-open")

    def switch_east(self, key="east-a", target="geo-east-bypass", closing_seq=3,
                    closed=7, opened_seq=4, arrived=8):
        staged = self.receive("stage-maintenance", 4, {
            "maintenance": "M1", "district": "east", "target_route": target})
        close = staged["transfer"]["commands"][0]["id"]
        closing = self.selector("east", closing_seq, closed, None, command=close,
                                result="executed", ref="east-closed")
        opening = closing["transfer"]["commands"][-1]["id"]
        return self.selector("east", opened_seq, arrived, target, command=opening,
                             result="executed", ref="east-bypass")


class MaintenanceTests(MaintenanceHelpers):
    """运行期新增管段与两条同源路径。"""

    def test_runtime_pipe_route_and_dual_supply_are_visible(self):
        self.add_pipe("spur")
        self.add_route({"id": "geo-east-alt", "plant": "geo", "district": "east",
                        "pipes": ["spur", "e"], "loss": 18, "capacity": 8})
        routes = {r["id"]: r for r in self.station.query("routes", {})["routes"]}
        self.assertIn("geo-east-alt", routes)
        self.assertEqual(routes["geo-east-alt"]["token"], "geo-east-alt")
        self.assertEqual(routes["geo-east-1"]["token"], "geo-east-1")
        self.assertIn("spur", [p["id"] for p in self.station.query("routes", {})["pipes"]])
        priced = self.station.query("quote", self.demand("east", 2, 10))
        self.assertIn("geo-east-alt", [o["route"] for o in priced["options"]])

    def test_two_route_source_refuses_implicit_route(self):
        self.add_pipe("spur")
        self.add_route({"id": "geo-east-alt", "plant": "geo", "district": "east",
                        "pipes": ["spur", "e"], "loss": 18, "capacity": 8})
        with self.assertRaises(DomainError) as problem:
            self.reserve("east-a")
        self.assertEqual(problem.exception.code, "route-ambiguous")
        chosen = self.reserve_on("east-a", "geo-east-alt")
        self.assertEqual(chosen["route"], "geo-east-alt")

    def test_same_plant_only_report_keeps_interval_without_route(self):
        self.add_pipe("spur")
        self.add_route({"id": "geo-east-alt", "plant": "geo", "district": "east",
                        "pipes": ["spur", "e"], "loss": 18, "capacity": 8})
        self.reserve_on("east-a", "geo-east-1")
        change = self.begin("east-a", "adopt")
        result = self.selector("east", 2, 3, "geo",
                               command=change["commands"][0]["id"], result="executed",
                               ref="east-plant-only")
        self.assertEqual(result["transfer"]["state"], "complete")
        interval = self.station.query("district", {"district": "east"})["intervals"][0]
        self.assertIsNone(interval["route"])
        self.assertEqual(interval["plant"], "geo")
        self.assertFalse(self.station.query("check", {})["ok"])
        report = self.receive("maintenance", 4, {
            "maintenance": "M1", "pipe": "main", "window": [6, 20]})
        kinds = {b["kind"] for b in report["assessment"]["blockers"]}
        self.assertIn("route-unproven", kinds)


class MaintenancePlanTests(MaintenanceHelpers):
    """检修计划：窗口、容量、未来替代路和独立区域。"""

    def setUp(self):
        super().setUp()
        self.bypass()
        self.serve_on()

    def test_plan_lists_unaffected_district_and_blocks_before_reroute(self):
        item = self.receive("maintenance", 3, {
            "maintenance": "M1", "pipe": "main", "window": [6, 20],
            "reason": "共同干管检查"})
        self.assertEqual(item["maintenance"]["state"], "planned")
        east = next(d for d in item["assessment"]["districts"] if d["district"] == "east")
        self.assertTrue(east["possible_pipe_use"] is True)
        # west 也经 main，属于受影响支路；north 走 alt，独立供热。
        self.assertIn("west", [d["district"] for d in item["assessment"]["districts"]])
        self.assertIn("north", item["assessment"]["unaffected"])
        kinds = {b["kind"] for b in item["assessment"]["blockers"]}
        self.assertIn("pipe-in-use", kinds)

    def test_independent_district_keeps_serving_through_planning(self):
        self.reserve("north-a", zone="north", start=4, end=20, plant="buffer", now=3)
        north = self.begin("north-a", "north-run", now=4)
        self.selector("north", 2, 5, "buffer",
                      command=north["commands"][0]["id"], result="executed",
                      ref="north-open", now=5)
        item = self.receive("maintenance", 5, {
            "maintenance": "M1", "pipe": "main", "window": [6, 16]})
        self.assertIn("north", item["assessment"]["unaffected"])
        view = self.station.query("district", {"district": "north"})
        self.assertEqual(view["supply_state"], "delivering")

    def test_planned_route_does_not_count_as_available_capacity(self):
        self.receive("maintenance", 3, {
            "maintenance": "M1", "pipe": "main", "window": [6, 20]})
        staged = self.receive("stage-maintenance", 4,
                              {"maintenance": "M1", "district": "east",
                               "target_route": "geo-east-bypass"})
        self.assertEqual(staged["transfer"]["state"], "closing")
        # 计划改路还没有现场回证：原 pipe/main 容量仍被占用。
        spot = self.station.query("quote", self.demand("west", 8, 18))
        self.assertEqual(spot["options"][0]["available"], 0)  # 现量仍占满共同干管
        with self.assertRaises(DomainError) as problem:
            self.receive("request-permit", 5, {"maintenance": "M1"})
        self.assertEqual(problem.exception.code, "maintenance-blocked")

    def test_stage_requires_physical_leave_and_new_actual_proof(self):
        self.receive("maintenance", 3, {
            "maintenance": "M1", "pipe": "main", "window": [6, 20]})
        staged = self.receive("stage-maintenance", 4,
                              {"maintenance": "M1", "district": "east",
                               "target_route": "geo-east-bypass"})
        change = staged["transfer"]
        close = change["commands"][0]["id"]
        closing = self.selector("east", 3, 7, None, command=close,
                                result="executed", ref="east-closed")
        self.assertEqual(closing["transfer"]["state"], "opening")
        opening = closing["transfer"]["commands"][-1]["id"]
        arrived = self.selector("east", 4, 8, "geo-east-bypass", command=opening,
                                result="executed", ref="east-bypass")
        self.assertEqual(arrived["transfer"]["state"], "complete")
        link = self.station.query("maintenance", {"maintenance": "M1"})["links"][0]
        self.assertEqual(link["target_route"], "geo-east-bypass")
        interval = self.station.query("district", {"district": "east"})["intervals"][-1]
        self.assertEqual(interval["route"], "geo-east-bypass")
        self.assertIsNone(interval["end"])


class PermitTests(MaintenanceHelpers):
    """授权边界：支路真正离开、未来安排不重新启用、许可不可凭旧回报复活。"""

    def setUp(self):
        super().setUp()
        self.bypass()
        self.serve_on()
        self.receive("maintenance", 3, {
            "maintenance": "M1", "pipe": "main", "window": [6, 20],
            "reason": "共同干管检查"})

    def test_permit_and_start_then_finish(self):
        self.switch_east()
        granted = self.receive("request-permit", 9, {"maintenance": "M1"})
        self.assertEqual(granted["permit"]["state"], "issued")
        started = self.receive("start-maintenance", 10, {
            "maintenance": "M1", "permit": granted["permit"]["id"]})
        self.assertEqual(started["maintenance"]["state"], "active")
        self.assertEqual(started["permit"]["state"], "active")
        finished = self.receive("finish-maintenance", 11, {"maintenance": "M1"})
        self.assertEqual(finished["maintenance"]["state"], "work-complete")
        view = self.station.query("permit", {"permit": granted["permit"]["id"]})
        self.assertTrue(view["permit"]["valid"])

    def test_future_booking_on_main_blocks_authorization(self):
        self.switch_east()
        # 未来仍有一条经过 main 的预约：检修期间不得重新启用。
        self.receive("reserve", 9, {"booking": "east-later", "route": "geo-east-1",
                                    "demand": self.demand("east", 21, 30)})
        with self.assertRaises(DomainError) as problem:
            self.receive("request-permit", 10, {"maintenance": "M1"})
        self.assertEqual(problem.exception.code, "maintenance-blocked")

    def test_pending_switch_onto_main_is_locked_after_authorization(self):
        self.switch_east()
        self.receive("reserve", 9, {"booking": "east-next", "route": "geo-east-bypass",
                                    "demand": self.demand("east", 21, 30)})
        self.receive("request-permit", 10, {"maintenance": "M1"})
        with self.assertRaises(DomainError) as problem:
            self.receive("transfer", 10, {"booking": "east-next",
                                          "transfer": "back-to-main",
                                          "target_route": "geo-east-1"})
        self.assertEqual(problem.exception.code, "maintenance-lock")

    def test_stale_proof_cannot_reissue_after_permit_closed(self):
        self.switch_east()
        granted = self.receive("request-permit", 9, {"maintenance": "M1"})
        self.receive("start-maintenance", 10, {
            "maintenance": "M1", "permit": granted["permit"]["id"]})
        self.receive("finish-maintenance", 11, {"maintenance": "M1"})
        outcome = self.receive("restore-maintenance", 12, {"maintenance": "M1"})
        if outcome["maintenance"]["state"] != "restored":
            change = outcome["started"][0]
            transfer = self.station.control.get(change["transfer"])
            close = transfer["commands"][0]["id"]
            closing = self.selector("east", 5, 13, None, command=close,
                                    result="executed", ref="east-restore-closed")
            opening = closing["transfer"]["commands"][-1]["id"]
            self.selector("east", 6, 14, "geo-east-1", command=opening,
                          result="executed", ref="east-restore")
            outcome = self.receive("restore-maintenance", 15, {"maintenance": "M1"})
        self.assertEqual(outcome["maintenance"]["state"], "restored")
        view = self.station.query("permit", {"permit": granted["permit"]["id"]})
        self.assertEqual(view["permit"]["state"], "closed")
        self.assertFalse(view["permit"]["valid"])
        # 已经停止的许可不能凭旧回报重新成立；新的检修须从头计划。
        self.receive("pipe", 16, {"pipe": {"id": "spur-2", "capacity": 8}})
        self.receive("route", 16, {"route": {
            "id": "geo-east-bypass-2", "plant": "geo", "district": "east",
            "pipes": ["spur-2", "e"], "loss": 20, "capacity": 8}})
        self.receive("maintenance", 17, {
            "maintenance": "M2", "pipe": "main", "window": [18, 30]})
        with self.assertRaises(DomainError) as problem:
            self.receive("request-permit", 17, {"maintenance": "M2"})
        self.assertEqual(problem.exception.code, "maintenance-blocked")


class DeferAndStatementTests(MaintenanceHelpers):
    """推迟与授权调整，以及班次对原承诺、计划切换和供热空档的解释。"""

    def setUp(self):
        super().setUp()
        self.bypass()
        self.serve_on()

    def test_authorized_reduction_keeps_promised_values(self):
        self.receive("maintenance", 3, {
            "maintenance": "M1", "pipe": "main", "window": [6, 20]})
        revised = self.receive("adjust-booking", 4, {
            "maintenance": "M1", "district": "east", "amount": 4,
            "authority": "调度值班长", "reason": "备用热源只能履行部分"})
        self.assertEqual(revised["booking"]["amount"], 4)
        query = self.station.query("maintenance", {"maintenance": "M1"})
        booking = query["links"][0]["bookings"][0]["booking"]
        self.assertEqual(booking["origin_amount"], 6)
        self.assertEqual(revised["maintenance"]["state"], "planned")

    def test_defer_keeps_moved_route_and_clears_permit(self):
        self.receive("maintenance", 3, {
            "maintenance": "M1", "pipe": "main", "window": [6, 20]})
        self.switch_east()
        granted = self.receive("request-permit", 9, {"maintenance": "M1"})
        self.assertEqual(granted["permit"]["state"], "issued")
        deferred = self.receive("defer-maintenance", 10, {
            "maintenance": "M1", "reason": "现场负荷偏高"})
        self.assertEqual(deferred["maintenance"]["state"], "deferred")
        interval = self.station.query("district", {"district": "east"})["intervals"][-1]
        self.assertEqual(interval["route"], "geo-east-bypass")
        permits = self.station.query("maintenance", {"maintenance": "M1"})["permits"]
        self.assertEqual(permits[-1]["state"], "revoked")
        resumed = self.receive("resume-maintenance", 11, {"maintenance": "M1"})
        self.assertIn(resumed["maintenance"]["state"], ("planned", "ready"))

    def test_statement_distinguishes_plan_switch_and_supply_gap(self):
        self.receive("maintenance", 3, {
            "maintenance": "M1", "pipe": "main", "window": [10, 30]})
        staged = self.receive("stage-maintenance", 8, {
            "maintenance": "M1", "district": "east",
            "target_route": "geo-east-bypass"})
        close = staged["transfer"]["commands"][0]["id"]
        closing = self.selector("east", 3, 10, None, command=close,
                                result="executed", ref="east-closed")
        opening = closing["transfer"]["commands"][-1]["id"]
        self.selector("east", 4, 13, "geo-east-bypass", command=opening,
                      result="executed", ref="east-bypass")
        self.receive("tick", 22, {})
        report = self.station.query("statement", {"window": [10, 20]})
        zone = report["districts"][0]
        self.assertEqual(zone["district"], "east")
        promised = next(c for c in zone["commitments"]
                        if c["booking"].startswith("east-a"))
        self.assertEqual(promised["promised"]["route"], "geo-east-1")
        self.assertTrue(promised["planned_switch"])
        self.assertEqual(promised["actual_switches"], ["geo-east-bypass"])
        self.assertGreater(promised["gap_ticks"], 0)
        # 10 时刻关闭、13 时刻才到位：这一格是真实供热空档，而不是“计划改路”。
        first = zone["periods"][0]
        self.assertEqual(first["window"], [10, 20])
        self.assertEqual(first["segments"][0]["phase"], "gap")
        self.assertEqual(first["segments"][0]["window"], [10, 13])
        self.assertEqual(first["segments"][1]["phase"], "steady")
        self.assertEqual(first["segments"][1]["accepted_route"], "geo-east-bypass")


class MaintenanceSafetyTests(MaintenanceHelpers):
    def test_quote_marks_route_through_authorized_pipe_as_locked(self):
        self.bypass()
        self.serve_on()
        self.receive("maintenance", 3, {
            "maintenance": "M1", "pipe": "main", "window": [6, 20]})
        self.switch_east()
        self.receive("request-permit", 9, {"maintenance": "M1"})
        quote = self.station.query("quote", {"district": "west", "window": [10, 20],
                                             "requested": 6, "minimum": 2,
                                             "temperature": 680,
                                             "route": "geo-west-1"})
        option = next(o for o in quote["options"] if o["route"] == "geo-west-1")
        self.assertEqual(option["decision"], "maintenance-lock")
        self.assertEqual(option["lock"]["id"], "M1")

    def test_outage_limit_blocks_plan(self):
        # 允许中断时长为 5 个刻度的 east：检修窗口超出后，计划不得算作可行。
        self.configuration["districts"] = [
            {**d, "maximum_outage": 5 if d["id"] == "east" else 0}
            for d in self.configuration["districts"]]
        from heatsite.site import Site
        self.station.site = Site(self.configuration)
        self.add_pipe("spur", 8, now=3)
        self.add_route({"id": "geo-east-bypass", "plant": "geo", "district": "east",
                        "pipes": ["spur", "e"], "loss": 18, "capacity": 8}, now=3)
        self.reserve_on("east-a", "geo-east-1", start=3, end=20, now=3)
        change = self.receive("transfer", 3, {"booking": "east-a",
                                              "transfer": "east-a-run"})
        self.selector("east", 2, 4, "geo-east-1",
                      command=change["commands"][0]["id"], result="executed",
                      ref="east-open", now=4)
        item = self.receive("maintenance", 4, {
            "maintenance": "M1", "pipe": "main", "window": [6, 20]})
        kinds = {b["kind"] for b in item["assessment"]["blockers"]}
        self.assertIn("pipe-in-use", kinds)
        self.assertNotEqual(item["maintenance"]["state"], "ready")


class ConfigurationTests(MaintenanceHelpers):
    def test_added_route_survives_reopen(self):
        self.bypass()
        self.station.close()
        with Station.opened(self.path) as reopened:
            routes = {r["id"] for r in reopened.query("routes", {})["routes"]}
            self.assertIn("geo-east-bypass", routes)
            self.assertIn("spur", {p["id"] for p in reopened.query("routes", {})["pipes"]})
        self.station = Station(self.path)
        self.addCleanup(self.station.close)

    def test_retiring_pipe_requires_alternative_and_blocks_old_route(self):
        self.bypass()
        # main 仍被 east、west 使用；没有替代路径时不能停用。
        with self.assertRaises(DomainError) as problem:
            self.receive("retire-pipe", 3, {"pipe": "main"})
        self.assertEqual(problem.exception.code, "pipe-required")
        self.receive("pipe", 3, {"pipe": {"id": "w-alt", "capacity": 8}})
        self.receive("route", 3, {"route": {
            "id": "geo-west-alt", "plant": "geo", "district": "west",
            "pipes": ["spur", "w"], "loss": 24, "capacity": 8}})
        self.receive("retire-pipe", 4, {"pipe": "main"})
        with self.assertRaises(DomainError) as problem:
            self.receive("reserve", 4, {"booking": "west-a", "route": "geo-west-1",
                                        "demand": self.demand("west", 4, 20)})
        self.assertIn(problem.exception.code, ("route-retired", "cannot-reserve"))
