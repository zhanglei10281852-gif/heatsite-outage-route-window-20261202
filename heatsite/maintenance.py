from __future__ import annotations

import json

from .model import DomainError, Span, canonical, identifier, integer, mapping, reject, text


WORK_STATES = ("planned", "ready", "authorized", "active")
OPEN_STATES = ("authorized", "active")
BUSY_STATES = ("authorized", "active", "work-complete")


class MaintenanceDesk:
    """管段检修的计划、改路、许可与复供。

    证据边界：
    - 计划里的“可用”必须来自当前热源与容量证据，未来替代路不计为已用容量。
    - 授权只承认已经形成物理区间、且路径编号绕开检修管段的支路。
    - 只看到热源、无法区分同源支路时，保留“可能仍占原管段”的状态。
    - 复供逐段实际确认；许可撤下后必须用新的现场观察重新申请。
    """

    def __init__(self, station):
        self.site = station.site
        self.store = station.store
        self.db = station.store.db
        self.telemetry = station.telemetry
        self.control = station.control
        self.commitments = station.commitments
        self.energy = station.energy

    # ---------- 读取 ----------

    def get(self, key):
        row = self.store.decoded("maintenances", self.store.one(
            "SELECT * FROM maintenances WHERE id=?", (key,)))
        if row is None:
            reject("unknown-maintenance", f"没有检修 {key}")
        return row

    def _links(self, key):
        return self.store.all(
            "SELECT * FROM maintenance_links WHERE maintenance=? ORDER BY district", (key,))

    def _permits(self, key):
        return self.store.decoded_table("permits", self.store.all(
            "SELECT * FROM permits WHERE maintenance=? ORDER BY issued,id", (key,)))

    def _permit(self, key):
        row = self.store.one("SELECT * FROM permits WHERE id=?", (key,))
        return self.store.decoded("permits", row) if row else None

    def _open_permit(self, key):
        row = self.store.one(
            "SELECT * FROM permits WHERE maintenance=? AND state IN ('issued','active') "
            "ORDER BY issued DESC LIMIT 1", (key,))
        return self.store.decoded("permits", row) if row else None

    def _set_state(self, key, state, reason="", evidence=None):
        row = self.get(key)
        payload = row["evidence"] if evidence is None else evidence
        self.db.execute(
            "UPDATE maintenances SET state=?,reason=?,changed=?,evidence=? WHERE id=?",
            (state, reason, self.store.current_tick(), canonical(payload), key),
        )

    def _log(self, kind, key, detail):
        self.store.log(self.store.current_tick(), kind, key, detail)

    # ---------- 路径与支路判断 ----------

    def _contains(self, route, pipe):
        return pipe in route.pipes

    def _district_routes(self, district):
        return self.site.routes_for_district(district)

    def _district_routes_with(self, district, pipe):
        return [r for r in self._district_routes(district) if self._contains(r, pipe)]

    def _district_has_pipe(self, district, pipe):
        return bool(self._district_routes_with(district, pipe))

    def _actual(self, district, now):
        """返回区域的实际路径判断。

        known=False 表示设备只报了热源而本区有多条同源路径，无法证实管段。
        possible_pipe=True/None 表示“可能仍占原管段”。
        """
        zone = self.site.district(district)
        interval = self.control.open_route(zone.id)
        observation, evidence = self.telemetry.selector(zone, now)
        token = observation["data"]["position"] if observation else None
        resolved = None
        ambiguous = False
        if token is not None:
            try:
                resolved = self.site.resolve_route(token, zone.id)
            except DomainError:
                ambiguous = True
        return {
            "district": zone.id,
            "interval": interval,
            "observation": observation,
            "evidence": evidence.as_dict(),
            "token": token,
            "route": resolved,
            "ambiguous": ambiguous,
        }

    def _on_pipe(self, state, pipe):
        """实际占用判断：True 已证实占用，False 已证实不占，None 无法判定。"""
        interval = state["interval"]
        if interval is not None:
            route_id = interval.get("route")
            if route_id:
                route = self.site.route_by_id(route_id)
                return self._contains(route, pipe)
            plant = interval["plant"]
            possible = self._district_routes_with(state["district"], pipe)
            same_plant = [r for r in possible if r.plant == plant]
            # 台账只存了热源而没有路径：同源若有可能经过该管段，就不能断言已离开。
            return None if same_plant else False
        resolved = state["route"]
        if resolved is not None:
            return self._contains(resolved, pipe)
        if state["token"] is not None and state["ambiguous"]:
            return None
        return False

    def _bookings(self, span, pipe):
        rows = self.store.all(
            """SELECT * FROM commitments WHERE state='reserved' AND end>? AND start<?
               ORDER BY start,id""",
            (span.start, span.end),
        )
        result = []
        for row in rows:
            try:
                route = self.commitments.route_of(row)
            except DomainError:
                continue
            if self._contains(route, pipe):
                result.append({**row, "resolved_route": route})
        return result

    def _outage(self, state, now, window):
        """确认送热的区域允许中断多久。

        已停供且尚未形成新物理区间时，空档从上一段区间的结束算起；
        仍在供热的区域没有空档。空档超过区域允许值即阻塞。
        """
        zone = self.site.district(state["district"])
        if zone.maximum_outage <= 0:
            return None
        interval = state["interval"]
        if interval is not None:
            return None
        last = self.store.one(
            """SELECT MAX(end) AS ended FROM route_intervals WHERE district=? AND end<=?""",
            (zone.id, now))
        if not last or last["ended"] is None:
            return None
        gap_start = last["ended"]
        if state["token"] is not None and not state["ambiguous"]:
            return None
        requested = max(now, window.start) - gap_start
        if requested <= zone.maximum_outage:
            return None
        return {"kind": "outage-limit", "district": zone.id, "gap_start": gap_start,
                "allowed": zone.maximum_outage, "observed_outage": requested}

    def _pending_reuse(self, pipe, district=None):
        scope = ""
        params = []
        if district is not None:
            scope = " AND t.district=?"
            params.append(district)
        rows = self.store.all(
            """SELECT t.id,t.district,t.state,t.target,t.booking FROM transfers t
               WHERE t.state IN ('closing','opening','blocked') AND t.target IS NOT NULL""" + scope +
            " ORDER BY t.id", tuple(params))
        result = []
        for row in rows:
            try:
                target = self.site.route_by_id(row["target"])
            except DomainError:
                continue
            if self._contains(target, pipe):
                result.append(row)
        return result

    # ---------- 评估 ----------

    def _assess(self, row, now, for_work=False):
        pipe = row["pipe"]
        span = Span(row["start"], row["end"])
        plan = row["plan"]
        blockers = []
        districts = []
        links = {link["district"]: link for link in self._links(row["id"])}
        candidates = [d for d in sorted(self.site.districts)
                      if self._district_has_pipe(d, pipe)]
        for district in candidates:
            state = self._actual(district, now)
            on_pipe = self._on_pipe(state, pipe)
            outage = self._outage(state, now, span)
            link = links.get(district)
            moved_route = None
            if link and link["target_route"]:
                try:
                    moved_route = self.site.route_by_id(link["target_route"])
                except DomainError:
                    moved_route = None
            avoiding = moved_route is not None and not self._contains(moved_route, pipe)
            current_booking = None
            if link and link["replacement_booking"]:
                current_booking = self.store.one(
                    "SELECT * FROM commitments WHERE id=?", (link["replacement_booking"],))
            if current_booking is None and state["interval"] is not None:
                current_booking = self.store.one(
                    "SELECT * FROM commitments WHERE id=?", (state["interval"]["booking"],))
            if current_booking is None:
                current_booking = self.store.one(
                    """SELECT * FROM commitments WHERE district=? AND state='reserved'
                       AND start<=? AND end>? ORDER BY start DESC LIMIT 1""",
                    (district, now, now))
            entry = {
                "district": district,
                "role": "feeder",
                "actual_route": state["route"].id if state["route"] else None,
                "actual_pipes": list(state["route"].pipes) if state["route"] else None,
                "actual_token": state["token"],
                "route_known": state["route"] is not None,
                "possible_pipe_use": on_pipe,
                "booking": current_booking["id"] if current_booking else None,
                "planned_route": moved_route.id if moved_route else None,
                "planned_avoids_pipe": avoiding,
            }
            if outage is not None:
                blockers.append(outage)
            if on_pipe is True:
                blockers.append({"kind": "pipe-in-use", "district": district,
                                 "route": entry["actual_route"], "booking": entry["booking"]})
            elif on_pipe is None:
                blockers.append({"kind": "route-unproven", "district": district,
                                 "token": state["token"],
                                 "interval": state["interval"]["booking"] if state["interval"] else None,
                                 "detail": "只看到热源或多条同源路径，无法确认是否已离开检修管段"})
            if link and link["replacement_booking"] and on_pipe is False:
                booking = self.store.one(
                    "SELECT start,end,amount,route FROM commitments WHERE id=?",
                    (link["replacement_booking"],))
                if booking and booking["end"] > now and not avoiding:
                    blockers.append({"kind": "replacement-on-pipe", "district": district})
            candidate_plan = plan.get("districts", {}).get(district)
            if on_pipe is not False and candidate_plan:
                entry["alternatives"] = candidate_plan.get("alternatives", [])
            districts.append(entry)
        # 未来的预约不得把检修管段重新纳入使用。
        if for_work:
            # 授权考虑从现在起的所有未来安排，而不只是检修窗口本身。
            horizon = Span(max(now, row["start"]), 1_000_000_000_000)
            for booking in self._bookings(horizon, pipe):
                if booking["end"] <= now:
                    continue
                if any(link and link["replacement_booking"] == booking["id"] for link in links.values()):
                    continue
                blockers.append({"kind": "future-use", "booking": booking["id"],
                                 "district": booking["district"], "route": booking["resolved_route"].id})
            for pending in self._pending_reuse(pipe):
                blockers.append({"kind": "pending-use", "transfer": pending["id"],
                                 "district": pending["district"], "target": pending["target"]})
        # 独立区域明确列为不受影响。
        unaffected = [d for d in sorted(self.site.districts) if d not in candidates]
        plan_ready = all(entry.get("planned_avoids_pipe") or entry["possible_pipe_use"] is False
                         for entry in districts)
        summary = {
            "maintenance": row["id"],
            "pipe": pipe,
            "window": [row["start"], row["end"]],
            "state": row["state"],
            "as_of": now,
            "districts": districts,
            "unaffected": unaffected,
            "plan_viable": plan_ready and not any(
                b["kind"] in {"no-alternative", "backup-short"} for b in blockers),
            "clear": not blockers,
            "blockers": blockers,
        }
        return summary

    # ---------- 计划 ----------

    def _plan_district(self, district, booking_row, pipe, now):
        span = Span(max(now, booking_row["start"]), booking_row["end"])
        if span.start >= span.end:
            return {"district": district, "alternatives": [], "reason": "booking-ended"}
        try:
            current = self.commitments.route_of(booking_row)
        except DomainError:
            current = None
        alternatives = []
        from .commitments import Demand
        demand = Demand(district, span, booking_row["amount"], booking_row["amount"],
                        booking_row["temperature"])
        for route in self.site.routes_for_district(district):
            if self._contains(route, pipe):
                continue
            try:
                option = self.commitments.option(route, demand, now, booking_row["id"],
                                                 requested=booking_row["amount"])
            except DomainError as failure:
                option = {"route": route.id, "plant": route.plant, "decision": failure.code,
                          "available": 0}
            option["pipes"] = list(route.pipes)
            alternatives.append(option)
        viable = sorted(
            (o for o in alternatives if o["decision"] in {"full", "partial"}
             and o.get("amount", 0) >= booking_row["amount"]),
            key=lambda o: (-o.get("amount", 0), o["route"]))
        return {
            "district": district,
            "booking": booking_row["id"],
            "current_route": current.id if current else None,
            "alternatives": alternatives,
            "suggested": viable[0]["route"] if viable else None,
            "backup_short": not viable,
        }

    def _refresh_plan(self, row, now):
        pipe = row["pipe"]
        span = Span(row["start"], row["end"])
        districts = {}
        bookings = self._bookings(span, pipe)
        for booking in bookings:
            districts[booking["district"]] = self._plan_district(
                booking["district"], booking, pipe, now)
        for district in sorted(self.site.districts):
            if district in districts or not self._district_has_pipe(district, pipe):
                continue
            link = next((l for l in self._links(row["id"]) if l["district"] == district), None)
            source = None
            if link:
                source = self.store.one(
                    "SELECT * FROM commitments WHERE id=?",
                    (link["replacement_booking"] or link["booking"],))
            if source is None:
                source = self.store.one(
                    """SELECT * FROM commitments WHERE district=? AND state='reserved'
                       AND start<? AND end>? ORDER BY start DESC LIMIT 1""",
                    (district, span.end, now))
            if source is not None:
                districts[district] = self._plan_district(district, source, pipe, now)
        plan = {**row["plan"], "districts": districts, "refreshed": now}
        self.db.execute("UPDATE maintenances SET plan=? WHERE id=?", (canonical(plan), row["id"]))
        row["plan"] = plan
        return plan

    # ---------- 操作 ----------

    def submit(self, raw, now):
        data = mapping(raw, "检修申请", ("maintenance", "pipe", "window"), ("reason", "defer"))
        key = identifier(data["maintenance"], "检修号")
        if self.store.one("SELECT id FROM maintenances WHERE id=?", (key,)):
            reject("maintenance-exists", "检修号已登记")
        pipe = self.site.pipe(identifier(data["pipe"], "管段"))
        span = Span.read(data["window"])
        if span.start < now:
            reject("past-window", "检修窗口须从当前或以后开始")
        if span.end - span.start > 2880:
            reject("window", "检修窗口至多两日")
        reason = text(data.get("reason", "计划检修"), "检修原因")
        overlapping = self.store.all(
            """SELECT id FROM maintenances WHERE pipe=? AND state IN
               ('planned','ready','authorized','active','work-complete')
               AND start<? AND end>? ORDER BY id""",
            (pipe.id, span.end, span.start))
        if overlapping:
            reject("maintenance-overlap", f"该管段已有未结检修 {overlapping[0]['id']}")
        deferred = bool(data.get("defer", False))
        state = "deferred" if deferred else "planned"
        self.db.execute(
            """INSERT INTO maintenances(id,pipe,start,end,state,created,changed,reason,plan,evidence)
               VALUES(?,?,?,?,?,?,?,?,?,?)""",
            (key, pipe.id, *span.pair(), state, now, now, reason,
             canonical({"units": [], "districts": {}}), canonical([])),
        )
        row = self.get(key)
        plan = self._refresh_plan(row, now)
        assessment = self._assess(row, now)
        if assessment["plan_viable"] and state == "planned":
            self._set_state(key, "ready")
            row = self.get(key)
            assessment = self._assess(row, now)
        self._log("maintenance-planned", key, {"pipe": pipe.id, "window": span.pair(),
                                               "state": row["state"], "plan": plan})
        return {"maintenance": row, "assessment": assessment}

    def stage(self, raw, now):
        data = mapping(raw, "分批改路", ("maintenance", "district"), ("target_route",))
        row = self.get(identifier(data["maintenance"], "检修号"))
        if row["state"] not in WORK_STATES + ("deferred",):
            reject("maintenance-state", f"当前状态 {row['state']} 不能改路")
        if row["state"] == "active":
            reject("maintenance-active", "检修已开工，不能重新安排支路")
        pipe = row["pipe"]
        district = self.site.district(identifier(data["district"], "换热区"))
        if not self._district_has_pipe(district.id, pipe):
            reject("district-unaffected", "该区域不经过检修管段")
        links = {link["district"]: link for link in self._links(row["id"])}
        link = links.get(district.id)
        source = None
        if link and link["replacement_booking"]:
            source = self.store.one(
                "SELECT * FROM commitments WHERE id=?", (link["replacement_booking"],))
        if source is None and link and link["booking"]:
            source = self.store.one("SELECT * FROM commitments WHERE id=?", (link["booking"],))
        if source is None:
            source = self.store.one(
                """SELECT * FROM commitments WHERE district=? AND state='reserved'
                   AND start<=? AND end>? ORDER BY start DESC LIMIT 1""",
                (district.id, now, now))
        if source is None:
            source = self.store.one(
                """SELECT * FROM commitments WHERE district=? AND state='reserved'
                   AND start<? AND end>? ORDER BY start,id LIMIT 1""",
                (district.id, row["end"], now))
        if source is None:
            catalog = {
                "district": district.id,
                "routes": [
                    {"route": r.id, "plant": r.plant, "pipes": list(r.pipes),
                     "avoids_pipe": not self._contains(r, pipe)}
                    for r in self.site.routes_for_district(district.id)
                ],
                "bookings": [
                    {"booking": b["id"], "start": b["start"], "end": b["end"],
                     "amount": b["amount"], "route": self.commitments.route_of(b).id}
                    for b in self.store.all(
                        """SELECT * FROM commitments WHERE district=? AND state='reserved'
                           AND end>? ORDER BY start,id""", (district.id, now))
                ],
            }
            reject("no-booking", "该区域在检修窗口内没有可调整的预约：" + canonical(catalog))
        plan = self._refresh_plan(row, now)
        detail = plan["districts"].get(district.id, {"alternatives": []})
        target = None
        if "target_route" in data:
            target = self.site.route_by_id(identifier(data["target_route"], "目标路径"))
            if target.district != district.id:
                reject("route-mismatch", "目标路径不属于该换热区")
            if self._contains(target, pipe):
                reject("target-on-pipe", "改路目标仍经过检修管段")
        else:
            suggested = detail.get("suggested")
            if suggested is None:
                reject("backup-short", "没有能兑现现有预约的替代路径")
            target = self.site.route_by_id(suggested)
        if source["route"] == target.id and self._contains(target, pipe) is False:
            reject("already-routed", "该预约已在目标路径上")
        demand_span = Span(max(now, source["start"]), source["end"])
        if demand_span.start >= demand_span.end:
            reject("no-booking", "该预约已没有剩余时段")
        from .commitments import Demand
        demand = Demand(district.id, demand_span, source["amount"], source["amount"],
                        source["temperature"])
        option = self.commitments.option(target, demand, now, source["id"],
                                         requested=source["amount"])
        if option["decision"] not in {"full", "partial"} or option.get("amount", 0) < source["amount"]:
            catalog = {"district": district.id, "booking": source["id"],
                       "amount": source["amount"], "target": target.id,
                       "decision": option["decision"],
                       "available": option.get("available"),
                       "options": [
                           {"route": o.id, "plant": o.plant, "pipes": list(o.pipes),
                            "avoids_pipe": not self._contains(o, pipe)}
                           for o in self.site.routes_for_district(district.id)]}
            reject("backup-short",
                   f"{target.id} 只能履行 {option.get('available', 0)}，原预约需要 {source['amount']}：" +
                   canonical(catalog))
        has_interval = self.store.one(
            "SELECT 1 FROM route_intervals WHERE booking=? LIMIT 1", (source["id"],))
        active = self.control.active(district.id)
        transfer = None
        if has_interval and demand_span.includes(now):
            if active:
                reject("transfer-busy", f"{district.id} 已有未结换路 {active['id']}")
            before = self.get(row["id"])
            self.commitments.truncate(source["id"], now, now,
                                      authority="maintenance", reason=f"检修 {row['id']} 改路",
                                      origin=row["id"])
            replacement = self.commitments.replacement(
                source, source, target.id, now, source["end"], source["amount"],
                authority="maintenance", reason=f"检修 {row['id']} 改路", origin=row["id"])
            transfer = self.control.begin(
                {"transfer": f"{row['id']}-{district.id}-{now}", "booking": replacement["id"]},
                now, source="maintenance", maintenance=row["id"])
            if link:
                self.db.execute(
                    """UPDATE maintenance_links SET booking=COALESCE(booking,?),
                       previous_route=COALESCE(previous_route,?),
                       replacement_booking=?,target_route=? WHERE maintenance=? AND district=?""",
                    (source["id"], source["route"], replacement["id"], target.id,
                     row["id"], district.id))
            else:
                self.db.execute(
                    """INSERT INTO maintenance_links(maintenance,district,booking,previous_route,
                           replacement_booking,target_route) VALUES(?,?,?,?,?,?)""",
                    (row["id"], district.id, source["id"], source["route"], replacement["id"], target.id))
            self._log("maintenance-reroute", row["id"],
                      {"district": district.id, "from": source["route"], "to": target.id,
                       "booking": replacement["id"], "transfer": transfer["id"]})
        else:
            bound = self.commitments.bind_route(source["id"], target.id, now,
                                                origin=row["id"], reason=f"检修 {row['id']} 改路")
            if link:
                self.db.execute(
                    """UPDATE maintenance_links SET booking=COALESCE(booking,?),
                       previous_route=COALESCE(previous_route,?),
                       replacement_booking=?,target_route=? WHERE maintenance=? AND district=?""",
                    (source["id"], source["route"], bound["id"], target.id, row["id"], district.id))
            else:
                self.db.execute(
                    """INSERT INTO maintenance_links(maintenance,district,booking,previous_route,
                           replacement_booking,target_route) VALUES(?,?,?,?,?,?)""",
                    (row["id"], district.id, source["id"], source["route"], bound["id"], target.id))
            self._log("maintenance-reroute", row["id"],
                      {"district": district.id, "from": source["route"], "to": target.id,
                       "booking": bound["id"], "transfer": None})
        current = self.get(row["id"])
        assessment = self._assess(current, now)
        if current["state"] == "planned" and assessment["plan_viable"]:
            self._set_state(row["id"], "ready")
            current = self.get(row["id"])
        return {"maintenance": current, "transfer": transfer, "assessment": assessment}

    def adjust(self, raw, now):
        data = mapping(raw, "授权调整预约", ("maintenance", "amount", "authority", "reason"),
                       ("district", "booking", "end"))
        row = self.get(identifier(data["maintenance"], "检修号"))
        if row["state"] in ("restored", "cancelled"):
            reject("maintenance-state", "检修已结束")
        if row["state"] == "active":
            reject("maintenance-active", "检修已开工，不能调整预约")
        authority = text(data["authority"], "调整授权")
        reason = text(data["reason"], "调整原因")
        amount = integer(data["amount"], "调整后出力", 1)
        end = integer(data["end"], "调整后结束") if "end" in data else None
        if "booking" in data:
            source = self.commitments.get(identifier(data["booking"], "预约"))
            if source["district"] not in {d for d in self.site.districts
                                          if self._district_has_pipe(d, row["pipe"])}:
                reject("district-unaffected", "该预约不在受检修影响的区域")
        else:
            district = self.site.district(identifier(data.get("district", ""), "换热区"))
            link = next((l for l in self._links(row["id"]) if l["district"] == district.id), None)
            booking_id = (link["replacement_booking"] or link["booking"]) if link else None
            if booking_id is None:
                active = self.store.one(
                    """SELECT id FROM commitments WHERE district=? AND state='reserved'
                       AND start<=? AND end>? ORDER BY start DESC LIMIT 1""",
                    (district.id, now, now))
                booking_id = active["id"] if active else None
            if booking_id is None:
                reject("no-booking", "该区域没有可调整的预约")
            source = self.commitments.get(booking_id)
        if not self.store.one("SELECT 1 FROM maintenance_links WHERE maintenance=? AND district=?",
                              (row["id"], source["district"])):
            self.db.execute(
                """INSERT OR IGNORE INTO maintenance_links(maintenance,district,booking,
                       previous_route,replacement_booking,target_route)
                   VALUES(?,?,?,?,?,NULL)""",
                (row["id"], source["district"], source["id"], source["route"], source["id"]))
        busy = self.control.active(source["district"])
        if busy and busy["booking"] == source["id"]:
            reject("transfer-busy", "该预约正在换路，须先完成现场回证")
        updated = self.commitments.amend(source["id"], now, amount=amount, end=end,
                                         authority=authority, reason=reason, origin=row["id"])
        self._refresh_plan(self.get(row["id"]), now)
        self._log("maintenance-adjust", row["id"],
                  {"booking": source["id"], "amount": amount, "authority": authority})
        current = self.get(row["id"])
        assessment = self._assess(current, now)
        if current["state"] == "planned" and assessment["plan_viable"]:
            self._set_state(row["id"], "ready")
            current = self.get(row["id"])
        return {"maintenance": current, "booking": updated, "assessment": assessment}

    def extend(self, raw, now):
        data = mapping(raw, "延长检修", ("maintenance", "end"), ("reason",))
        row = self.get(identifier(data["maintenance"], "检修号"))
        if row["state"] not in ("planned", "ready", "authorized", "active"):
            reject("maintenance-state", f"当前状态 {row['state']} 不能延长")
        end = integer(data["end"], "新结束时刻")
        if end <= row["end"]:
            reject("window", "延期后的结束须晚于原窗口")
        if end <= now:
            reject("window", "延期后的结束须晚于当前时刻")
        reason = text(data.get("reason", "延续检修窗口"), "延期原因")
        self.db.execute("UPDATE maintenances SET end=?,changed=?,reason=? WHERE id=?",
                        (end, now, reason, row["id"]))
        self._refresh_plan(self.get(row["id"]), now)
        self._log("maintenance-extended", row["id"], {"from": row["end"], "to": end})
        return {"maintenance": self.get(row["id"]), "assessment": self._assess(self.get(row["id"]), now)}

    def defer(self, raw, now):
        data = mapping(raw, "推迟检修", ("maintenance", "reason"))
        row = self.get(identifier(data["maintenance"], "检修号"))
        if row["state"] in ("active", "work-complete"):
            reject("maintenance-active", "检修已开工，不能推迟；请完成或取消")
        if row["state"] in ("restored", "cancelled"):
            reject("maintenance-state", "检修已结束")
        reason = text(data["reason"], "推迟原因")
        permit = self._open_permit(row["id"])
        if permit:
            self._revoke(permit["id"], now, "deferred")
        self._set_state(row["id"], "deferred", reason)
        self._log("maintenance-deferred", row["id"], {"reason": reason,
                                                      "routes_kept": [l["target_route"] for l in self._links(row["id"])]})
        return {"maintenance": self.get(row["id"]), "assessment": self._assess(self.get(row["id"]), now)}

    def resume(self, raw, now):
        data = mapping(raw, "恢复检修计划", ("maintenance",))
        row = self.get(identifier(data["maintenance"], "检修号"))
        if row["state"] != "deferred":
            reject("maintenance-state", "只有已推迟的检修可以恢复计划")
        self._refresh_plan(row, now)
        assessment = self._assess(row, now)
        self._set_state(row["id"], "ready" if assessment["plan_viable"] else "planned")
        self._log("maintenance-resumed", row["id"], assessment)
        return {"maintenance": self.get(row["id"]), "assessment": self._assess(self.get(row["id"]), now)}

    def cancel(self, raw, now):
        data = mapping(raw, "取消检修", ("maintenance", "reason"))
        row = self.get(identifier(data["maintenance"], "检修号"))
        if row["state"] in ("active", "work-complete"):
            reject("maintenance-active", "检修已开工，不能直接取消；请完成复供")
        if row["state"] in ("restored", "cancelled"):
            return {"maintenance": row}
        permit = self._open_permit(row["id"])
        if permit:
            self._revoke(permit["id"], now, "cancelled")
        self._set_state(row["id"], "cancelled", text(data["reason"], "取消原因"))
        self._log("maintenance-cancelled", row["id"], {})
        return {"maintenance": self.get(row["id"])}

    # ---------- 许可 ----------

    def _terminal_permits(self, key):
        return self.store.all(
            "SELECT * FROM permits WHERE maintenance=? AND state IN ('closed','revoked') "
            "ORDER BY issued DESC", (key,))

    def _freshness_check(self, row, now):
        terminal = self._terminal_permits(row["id"])
        if not terminal:
            return []
        since = max(p["ended"] or p["issued"] for p in terminal)
        stale = []
        summary = self._assess(row, now)
        for entry in summary["districts"]:
            state = self._actual(entry["district"], now)
            obs = state["observation"]
            if obs is None or obs["captured"] <= since:
                stale.append({"district": entry["district"], "since": since,
                              "observation": obs["id"] if obs else None})
        return stale

    def _issue_permit(self, key, now, summary):
        sequence = self.store.one("SELECT COALESCE(MAX(rowid),0)+1 AS n FROM permits")["n"]
        permit_id = f"permit-{sequence}"
        self.db.execute(
            """INSERT INTO permits(id,maintenance,state,issued,evidence)
               VALUES(?,?,'issued',?,?)""",
            (permit_id, key, now, canonical(summary)),
        )
        self._set_state(key, "authorized", "", canonical(summary))
        self._log("permit-issued", key, {"permit": permit_id, "blockers": summary["blockers"]})
        return self._permit(permit_id)

    def _revoke(self, permit_id, now, reason):
        permit = self._permit(permit_id)
        if permit is None or permit["state"] not in ("issued", "active"):
            return permit
        self.db.execute(
            "UPDATE permits SET state='revoked',ended=?,reason=? WHERE id=?",
            (now, reason, permit_id),
        )
        self._log("permit-revoked", permit["maintenance"], {"permit": permit_id, "reason": reason})
        return self._permit(permit_id)

    def request(self, raw, now):
        data = mapping(raw, "申请检修许可", ("maintenance",))
        row = self.get(identifier(data["maintenance"], "检修号"))
        if row["state"] in ("deferred", "cancelled", "restored"):
            reject("maintenance-state", f"当前状态 {row['state']} 不能申请许可")
        open_permit = self._open_permit(row["id"])
        if open_permit:
            return {"maintenance": row, "permit": open_permit,
                    "assessment": self._assess(row, now)}
        self._refresh_plan(row, now)
        row = self.get(row["id"])
        if not self._assess(row, now)["plan_viable"]:
            reject("maintenance-blocked", "计划中的替代路径不能履行现有承诺")
        stale = self._freshness_check(row, now)
        if stale:
            reject("stale-permit-proof",
                   "上一次许可结束后尚缺现场确认：" + "、".join(s["district"] for s in stale))
        summary = self._assess(row, now, for_work=True)
        if summary["blockers"]:
            kinds = "、".join(sorted({b["kind"] for b in summary["blockers"]}))
            reject("maintenance-blocked", f"尚不能授权：{kinds}")
        permit = self._issue_permit(row["id"], now, summary)
        return {"maintenance": self.get(row["id"]), "permit": permit, "assessment": summary}

    def start(self, raw, now):
        data = mapping(raw, "现场开工", ("maintenance",), ("permit",))
        row = self.get(identifier(data["maintenance"], "检修号"))
        permit = self._open_permit(row["id"])
        if permit is None or permit["state"] != "issued":
            reject("no-permit", "没有可用的开工许可")
        if "permit" in data and identifier(data["permit"], "许可号") != permit["id"]:
            reject("permit-mismatch", "许可号与当前有效许可不符")
        self._refresh_plan(self.get(row["id"]), now)
        row = self.get(row["id"])
        summary = self._assess(row, now, for_work=True)
        if summary["blockers"]:
            self._revoke(permit["id"], now, "precondition-lost")
            kinds = "、".join(sorted({b["kind"] for b in summary["blockers"]}))
            reject("maintenance-blocked", f"现场条件已变化，许可作废：{kinds}")
        self.db.execute("UPDATE permits SET state='active',started=? WHERE id=?", (now, permit["id"]))
        self._set_state(row["id"], "active", "", canonical(summary))
        self._log("maintenance-started", row["id"], {"permit": permit["id"]})
        return {"maintenance": self.get(row["id"]), "permit": self._permit(permit["id"]),
                "assessment": summary}

    def finish(self, raw, now):
        data = mapping(raw, "检修完工", ("maintenance",))
        row = self.get(identifier(data["maintenance"], "检修号"))
        if row["state"] != "active":
            reject("maintenance-state", "只有已开工的检修可以完工")
        summary = self._assess(row, now, for_work=True)
        hard = [b for b in summary["blockers"] if b["kind"] in
                {"pipe-in-use", "route-unproven", "future-use", "pending-use"}]
        if hard:
            kinds = "、".join(sorted({b["kind"] for b in hard}))
            reject("maintenance-blocked", f"还有支路可能占用检修管段：{kinds}")
        self._set_state(row["id"], "work-complete", "", canonical(summary))
        self._log("maintenance-work-complete", row["id"], summary)
        return {"maintenance": self.get(row["id"]), "assessment": summary}

    def restore(self, raw, now):
        data = mapping(raw, "复供", ("maintenance",), ("district",))
        row = self.get(identifier(data["maintenance"], "检修号"))
        if row["state"] not in ("work-complete", "restored"):
            reject("maintenance-state", "只有完工后的检修可以复供")
        if row["state"] == "restored":
            return {"maintenance": row, "restored": [], "pending": [],
                    "permit": self.store.decoded("permits", self.store.one(
                        "SELECT * FROM permits WHERE maintenance=? ORDER BY issued DESC LIMIT 1",
                        (row["id"],)))}
        only = identifier(data["district"], "换热区") if "district" in data else None
        links = self._links(row["id"])
        started = []
        pending = []
        blocked = []
        for link in links:
            if only is not None and link["district"] != only:
                continue
            district = self.site.district(link["district"])
            active = self.control.active(district.id)
            if active:
                if active["booking"] and link["replacement_booking"] == active["booking"]:
                    pending.append({"district": district.id, "transfer": active["id"],
                                    "state": active["state"]})
                else:
                    blocked.append({"district": district.id, "transfer": active["id"]})
                continue
            interval = self.control.open_route(district.id)
            if interval and link["previous_route"] and \
                    (interval["route"] or interval["plant"]) == link["previous_route"]:
                continue
            source = None
            if link["replacement_booking"]:
                source = self.store.one(
                    "SELECT * FROM commitments WHERE id=?", (link["replacement_booking"],))
            original = self.store.one("SELECT * FROM commitments WHERE id=?", (link["booking"],))
            if original is None or not link["previous_route"]:
                blocked.append({"district": district.id, "reason": "missing-origin"})
                continue
            route = self.site.route_by_id(link["previous_route"])
            end = original["origin_end"] or original["end"]
            amount = original["origin_amount"] or original["amount"]
            if end <= now:
                continue
            from .commitments import Demand
            demand = Demand(district.id, Span(now, end), amount, amount, original["temperature"])
            option = self.commitments.option(route, demand, now,
                                             source["id"] if source else original["id"],
                                             requested=amount)
            if option["decision"] not in {"full", "partial"} or option.get("amount", 0) < amount:
                available = option.get("amount", 0)
                if available < district.critical_minimum:
                    blocked.append({"district": district.id, "reason": "restore-capacity",
                                    "available": available, "required": amount})
                    continue
                amount = available
            if source is not None:
                self.commitments.truncate(source["id"], now, now, authority="restore",
                                          reason=f"检修 {row['id']} 复供", origin=row["id"])
            restored_booking = self.commitments.replacement(
                original, original, route.id, now, end, amount,
                authority="restore", reason=f"检修 {row['id']} 复供", origin=row["id"])
            transfer = self.control.begin(
                {"transfer": f"{row['id']}-restore-{district.id}-{now}",
                 "booking": restored_booking["id"]}, now,
                source="restore", maintenance=row["id"])
            self.db.execute(
                "UPDATE maintenance_links SET replacement_booking=?,target_route=? "
                "WHERE maintenance=? AND district=?",
                (restored_booking["id"], route.id, row["id"], district.id))
            started.append({"district": district.id, "transfer": transfer["id"],
                            "booking": restored_booking["id"], "route": route.id,
                            "state": transfer["state"]})
            self._log("maintenance-restore-start", row["id"],
                      {"district": district.id, "transfer": transfer["id"], "route": route.id})
        links = self._links(row["id"])
        remaining = []
        for link in links:
            interval = self.control.open_route(link["district"])
            done = (interval is not None and link["previous_route"] and
                    (interval["route"] or interval["plant"]) == link["previous_route"])
            active = self.control.active(link["district"])
            if not done or active:
                remaining.append({"district": link["district"],
                                  "transfer": active["id"] if active else None})
        if not remaining and not blocked and links:
            permit = self._open_permit(row["id"])
            if permit:
                self.db.execute("UPDATE permits SET state='closed',ended=? WHERE id=?",
                                (now, permit["id"]))
                self._log("permit-closed", row["id"], {"permit": permit["id"]})
            self._set_state(row["id"], "restored", "", canonical(
                {"restored": [l["district"] for l in links], "as_of": now}))
            self._log("maintenance-restored", row["id"], {})
        return {"maintenance": self.get(row["id"]), "started": started,
                "pending": pending + remaining, "blocked": blocked,
                "permit": self._open_permit(row["id"])}

    # ---------- 查询 ----------

    def pipe_guard(self, route, window):
        """新建预约或换路前的管段检修闸门。"""
        if route is None:
            return None
        rows = self.store.all(
            """SELECT id,pipe,start,end,state FROM maintenances
               WHERE state IN ('authorized','active') AND start<? AND end>? ORDER BY id""",
            (window.end, window.start))
        for row in rows:
            if row["pipe"] in route.pipes:
                return row
        return None

    def query(self, raw, now):
        fields = mapping(raw, "查检修", ("maintenance",), ("permit",))
        row = self.get(identifier(fields["maintenance"], "检修号"))
        links = self._links(row["id"])
        detail = []
        for link in links:
            bookings = []
            for key in (link["booking"], link["replacement_booking"]):
                if key is None:
                    continue
                booking = self.store.one("SELECT * FROM commitments WHERE id=?", (key,))
                if booking is None:
                    continue
                changes = self.store.all(
                    "SELECT * FROM booking_changes WHERE booking=? ORDER BY changed,id", (key,))
                bookings.append({"booking": self.store.decoded("commitments", booking),
                                 "changes": changes})
            actual = self._actual(link["district"], now)
            actual["route_view"] = self.site.route_view(actual["route"]) if actual["route"] else None
            detail.append({**link, "bookings": bookings,
                           "actual": {k: v for k, v in actual.items() if k != "route"},
                           "actual_route": actual["route_view"]})
        result = {
            "maintenance": row,
            "links": detail,
            "permits": self._permits(row["id"]),
            "assessment": self._assess(row, now, for_work=True),
            "plan_assessment": self._assess(row, now),
        }
        if "permit" in fields:
            permit = self._permit(identifier(fields["permit"], "许可号"))
            if permit is None or permit["maintenance"] != row["id"]:
                reject("unknown-permit", "该许可不属于此检修")
            result["permit"] = permit
        return result

    def list(self, raw, now):
        fields = mapping(raw, "检修列表", optional=("state", "district", "limit"))
        state = fields.get("state", "all")
        if state not in ("all", "active", "closed", "deferred"):
            reject("format", "检修状态筛选无效")
        limit = integer(fields.get("limit", 100), "最大条数", 1, 200)
        district = identifier(fields["district"], "换热区") if "district" in fields else None
        rows = self.store.all("SELECT * FROM maintenances ORDER BY created,id LIMIT ?", (limit,))
        output = []
        for row in rows:
            row = self.store.decoded("maintenances", row)
            if state == "active" and row["state"] not in ("planned", "ready", "authorized", "active", "work-complete"):
                continue
            if state == "closed" and row["state"] not in ("restored", "cancelled"):
                continue
            if state == "deferred" and row["state"] != "deferred":
                continue
            if district is not None and not self._district_has_pipe(district, row["pipe"]):
                continue
            output.append({"maintenance": row,
                           "permit": self._open_permit(row["id"])})
        return output

    def permit(self, raw, now):
        fields = mapping(raw, "查施工许可", ("permit",))
        permit = self._permit(identifier(fields["permit"], "许可号"))
        if permit is None:
            reject("unknown-permit", "没有该施工许可")
        row = self.get(permit["maintenance"])
        permit["valid"] = permit["state"] in ("issued", "active") and \
            row["state"] in ("authorized", "active", "work-complete")
        return {"permit": permit, "maintenance": row,
                "assessment": self._assess(row, now, for_work=True)}

    def trace(self, raw, now):
        fields = mapping(raw, "追溯检修", ("kind", "id"), ("limit",))
        kind = fields["kind"]
        key = identifier(fields["id"], "凭据号")
        limit = integer(fields.get("limit", 200), "最大证据项", 1, 500)
        if kind == "maintenance":
            row = self.get(key)
            history = self.store.history(subject=key, limit=limit)
            refs = []
            for link in self._links(key):
                for booking in (link["booking"], link["replacement_booking"]):
                    if booking:
                        for interval in self.store.all(
                                "SELECT opened_by,closed_by FROM route_intervals WHERE booking=?",
                                (booking,)):
                            refs.extend(r for r in (interval["opened_by"], interval["closed_by"]) if r)
            permits = self._permits(key)
            for permit in permits:
                refs.extend(permit["evidence"].get("blockers", []) or [])
            return {"maintenance": row, "links": self._links(key), "permits": permits,
                    "history": history, "observation_refs": list(dict.fromkeys(refs))}
        if kind == "permit":
            permit = self._permit(key)
            if permit is None:
                reject("unknown-permit", "没有该施工许可")
            row = self.get(permit["maintenance"])
            return {"permit": permit, "maintenance": row,
                    "history": self.store.history(subject=row["id"], limit=limit)}
        reject("format", "可追溯 maintenance 或 permit")
