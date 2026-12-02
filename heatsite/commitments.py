from __future__ import annotations

from dataclasses import dataclass
from .model import Band, Evidence, Span, canonical, identifier, integer, mapping, reject


@dataclass(frozen=True, slots=True)
class Demand:
    district: str
    window: Span
    requested: int
    minimum: int
    temperature: int
    route: str | None = None


class Commitments:
    def __init__(self, site, store, telemetry):
        self.site = site
        self.store = store
        self.db = store.db
        self.telemetry = telemetry

    def parse_demand(self, raw, now):
        item = mapping(raw, "需求", ("district", "window", "requested", "minimum", "temperature"), ("route",))
        district = self.site.district(identifier(item["district"], "换热区"))
        window = Span.read(item["window"])
        if window.start < now:
            reject("past-window", "不得从过去开始预留新供热")
        if window.end - window.start > 2880:
            reject("window", "单项预约最多覆盖两日")
        requested = integer(item["requested"], "申请功率", district.critical_minimum)
        minimum = integer(item["minimum"], "接受的最低功率", district.critical_minimum, requested)
        route_id = identifier(item["route"], "路径") if "route" in item else None
        return Demand(
            district.id,
            window,
            requested,
            minimum,
            integer(item["temperature"], "最低供温", district.minimum_temperature, 2000),
            route_id,
        )

    def route_of(self, row):
        """解析预约所绑定的路径；历史预约可停留在已停用管段上以保留原承诺。"""
        return self.site.route(row["plant"], row["district"], row.get("route"), allow_retired=True)

    def route_label(self, row):
        return self.route_of(row).id

    def get(self, ref):
        row = self.store.decoded("commitments", self.store.one("SELECT * FROM commitments WHERE id=?", (ref,)))
        if row is None:
            reject("unknown-booking", f"没有供热预约 {ref}")
        return row

    def conflict(self, district, window, excluded=None):
        return self.store.one(
            """SELECT id,start,end FROM commitments
               WHERE state='reserved' AND district=? AND end>? AND start<? AND id IS NOT ?
               ORDER BY start,id LIMIT 1""",
            (district, window.start, window.end, excluded),
        )

    def _overlap(self, window, excluded):
        return self.store.all(
            """SELECT id,district,plant,start,end,amount,route FROM commitments
               WHERE state='reserved' AND end>? AND start<? AND id IS NOT ?
               ORDER BY start,id""",
            (window.start, window.end, excluded),
        )

    def _physical_hold(self, route, excluded, at):
        rows = self.store.all(
            """SELECT b.id,b.district,b.plant,b.amount,b.end,b.route FROM route_intervals r
                 JOIN commitments b ON b.id=r.booking
               WHERE r.end IS NULL AND b.id IS NOT ? AND b.end<=? ORDER BY b.id""",
            (excluded, at),
        )
        unsure = self.store.all(
            """SELECT b.id,b.plant,b.district,b.amount,b.end,b.route FROM transfers t
                 JOIN commitments b ON b.id=t.booking
               WHERE t.target IS NOT NULL AND t.state IN ('opening','blocked')
                 AND b.end<=? AND b.id IS NOT ? AND EXISTS(
                   SELECT 1 FROM commands c WHERE c.transfer=t.id AND c.target IS NOT NULL
                     AND c.state IN ('pending','unknown','proved'))
               ORDER BY b.id""",
            (at, excluded),
        )
        units = {}
        for row in rows + unsure:
            old = self.site.route(row["plant"], row["district"], row.get("route"), allow_retired=True)
            if old.plant == route.plant:
                units.setdefault(f"plant/{route.plant}", []).append(row)
            if old.id == route.id:
                units.setdefault(f"route/{route.id}", []).append(row)
            for pipe in set(old.pipes).intersection(route.pipes):
                units.setdefault(f"pipe/{pipe}", []).append(row)
        return units

    def _limits(self, route, plant_capacity, window, excluded, now):
        limits = {f"plant/{route.plant}": plant_capacity,
                  f"route/{route.id}": route.capacity}
        limits.update({f"pipe/{p}": self.site.pipes[p].capacity for p in route.pipes})
        rows = self._overlap(window, excluded)
        at = window.start
        markers = sorted({at, *(r["start"] for r in rows if at < r["start"] < window.end)})
        open_routes = self.store.all(
            """SELECT b.id,b.district,b.plant,b.end,b.amount FROM route_intervals r
                 JOIN commitments b ON b.id=r.booking
               WHERE r.end IS NULL AND b.id IS NOT ? AND b.end>? AND b.end<?""",
            (excluded, window.start, window.end),
        )
        unreconciled = self.store.all(
            """SELECT b.end FROM transfers t JOIN commitments b ON b.id=t.booking
               WHERE t.state IN ('opening','blocked') AND t.target IS NOT NULL
                 AND b.id IS NOT ? AND b.end>? AND b.end<?""",
            (excluded, window.start, window.end),
        )
        markers = sorted({*markers, *(row["end"] for row in open_routes + unreconciled)})
        available = route.capacity
        binding = {"resource": f"route/{route.plant}/{route.district}", "time": at, "commitments": []}
        for tick in markers:
            current = {resource: {} for resource in limits}
            for row in rows:
                if not row["start"] <= tick < row["end"]:
                    continue
                try:
                    candidate = self.site.route(row["plant"], row["district"], row.get("route"),
                                                allow_retired=True)
                except Exception:
                    continue
                if candidate.plant == route.plant:
                    current[f"plant/{route.plant}"][row["id"]] = row["amount"]
                if candidate.id == route.id:
                    current[f"route/{route.id}"][row["id"]] = row["amount"]
                for pipe in set(candidate.pipes).intersection(route.pipes):
                    current[f"pipe/{pipe}"][row["id"]] = row["amount"]
            for resource, held in self._physical_hold(route, excluded, tick).items():
                if resource not in current:
                    continue
                for row in held:
                    if row["district"] != route.district or row["end"] > now:
                        current[resource][row["id"]] = row["amount"]
            for resource, limit in limits.items():
                remaining = max(0, limit - sum(current[resource].values()))
                if remaining < available:
                    available = remaining
                    binding = {
                        "resource": resource,
                        "time": tick,
                        "commitments": sorted(current[resource]),
                    }
        return available, binding

    def maintenance_lock(self, route, window):
        rows = self.store.all(
            """SELECT id,pipe,start,end FROM maintenances
               WHERE state IN ('authorized','active') AND start<? AND end>? ORDER BY id""",
            (window.end, window.start))
        for row in rows:
            if row["pipe"] in route.pipes:
                return row
        return None

    def option(self, route, demand, now, excluded=None, requested=None):
        lock = self.maintenance_lock(route, demand.window)
        if lock is not None:
            return {"plant": route.plant, "district": route.district, "route": route.id,
                    "route_pipes": list(route.pipes), "decision": "maintenance-lock",
                    "available": 0, "lock": lock,
                    "evidence": Evidence(False, "maintenance-lock", ()).as_dict()}
        plant = self.site.plant(route.plant)
        facts, evidence = self.telemetry.plant_facts(plant, now)
        result = {"plant": route.plant, "district": route.district, "route": route.id,
                  "route_pipes": list(route.pipes), "evidence": evidence.as_dict()}
        if facts is None:
            return {**result, "decision": evidence.code, "available": 0}
        temp = Band.read(facts["temperature"], "工况温度", -500, 2000)
        result["delivery_temperature"] = [temp.low - route.loss, temp.high - route.loss]
        lower = result["delivery_temperature"][0]
        if lower < demand.temperature:
            return {**result, "decision": "temperature", "available": 0}
        avail, binding = self._limits(route, facts["capacity"][0], demand.window, excluded, now)
        result.update(available=avail, binding=binding)
        if avail < demand.minimum:
            return {**result, "decision": "capacity"}
        want = demand.requested if requested is None else requested
        decision = "full" if avail >= want else "partial"
        return {**result, "decision": decision, "amount": min(avail, want)}

    def _option_for(self, demand, route, now, requested=None):
        return self.option(route, demand, now, requested=requested)

    def quote(self, raw, now):
        demand = self.parse_demand(raw, now)
        prior = self.conflict(demand.district, demand.window)
        if prior:
            return {"decision": "overlap", "conflict": prior, "options": []}
        options = [self._option_for(demand, route, now) for route in self.site.candidate_routes(demand.district)]
        viable = sorted(
            (o for o in options if o["decision"] in {"full", "partial"}),
            key=lambda o: (-o["amount"], o["plant"], o["route"]),
        )
        suggestion = viable[0] if viable else None
        return {"decision": viable[0]["decision"] if viable else "unavailable", "options": options,
                "suggestion": self.site.route_token(self.site.route_by_id(suggestion["route"]))
                if suggestion else None,
                "suggestion_route": suggestion["route"] if suggestion else None,
                "suggestion_plant": suggestion["plant"] if suggestion else None}

    def _selected_route(self, item, demand):
        if "route" in item:
            route_id = identifier(item["route"], "路径")
            if "plant" in item:
                return self.site.route(identifier(item["plant"], "指定热源"), demand.district, route_id)
            return self.site.route_by_id(route_id)
        if "plant" not in item:
            return None
        plant = identifier(item["plant"], "指定热源")
        return self.site.route(plant, demand.district)

    def reserve(self, raw, now):
        item = mapping(raw, "供热预约", ("booking", "demand"), ("plant", "route"))
        ref = identifier(item["booking"], "预约号")
        if self.store.one("SELECT id FROM commitments WHERE id=?", (ref,)):
            reject("booking-exists", f"预约号已存在 {ref}")
        demand = self.parse_demand(item["demand"], now)
        if demand.route is not None and "route" in item and item["route"] != demand.route:
            reject("format", "预约与需求给出的路径不一致")
        if demand.route is not None and "plant" in item:
            route = self.site.route_by_id(demand.route)
            if route.plant != item["plant"]:
                reject("format", "预约热源与需求路径不一致")
        chosen = item.get("route", demand.route)
        if chosen is not None:
            route = self.site.route_by_id(identifier(chosen, "路径"))
            if route.district != demand.district:
                reject("route-mismatch", "预约路径不属于该换热区")
        quote = self.quote(item["demand"], now)
        if quote["decision"] == "overlap":
            reject("overlap", f"与同区预约 {quote['conflict']['id']} 重叠")
        if chosen is not None:
            selected = self.site.route_by_id(chosen)
        else:
            selected = self._selected_route(item, demand)
        if selected is None and quote["suggestion_route"] is not None:
            selected = self.site.route_by_id(quote["suggestion_route"])
        if selected is None:
            reject("cannot-reserve", "没有满足最低出力和温度的路径")
        result = next((o for o in quote["options"] if o["route"] == selected.id), None)
        if result is None:
            reject("cannot-reserve", f"{selected.id} 当前不可预留")
        if result["decision"] not in {"full", "partial"}:
            reject("cannot-reserve", f"{selected.id} 当前不可预留：{result['decision']}")
        self.db.execute(
            """INSERT INTO commitments(id,district,plant,start,end,requested,amount,
                   temperature,route,origin_route,origin_amount,origin_end,
                   state,created,changed,evidence)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,'reserved',?,?,?)""",
            (ref, demand.district, selected.plant, *demand.window.pair(), demand.requested,
             result["amount"], demand.temperature, selected.id, selected.id, result["amount"],
             demand.window.end, now, now, canonical(result)),
        )
        self.store.log(now, "reserved", ref, result)
        return self.get(ref)

    def cancellation(self, raw, now):
        data = mapping(raw, "撤销预约", ("booking",))
        ref = identifier(data["booking"], "预约号")
        row = self.get(ref)
        if row["state"] == "cancelled":
            return row
        active = self.store.one(
            "SELECT id FROM transfers WHERE booking=? AND state IN ('closing','opening','blocked')",
            (ref,),
        )
        if active:
            reject("active-transfer", f"存在未结换源 {active['id']}")
        delivered = self.store.one("SELECT start FROM route_intervals WHERE booking=? LIMIT 1", (ref,))
        if delivered:
            reject("physical-supply", "已经形成物理供热区间，须经停供或换源收尾")
        self.db.execute("UPDATE commitments SET state='cancelled',changed=? WHERE id=?", (now, ref))
        self.store.log(now, "cancelled", ref, {"previous": row["state"]})
        return self.get(ref)

    def operable(self, booking, now):
        span = Span(booking["start"], booking["end"])
        if booking["state"] != "reserved" or not span.includes(now):
            return Evidence(False, "outside-booking", detail="当前不在有效预约窗口")
        demand = Demand(booking["district"], Span(now, span.end), booking["amount"], booking["amount"],
                        booking["temperature"])
        route = self.route_of(booking)
        option = self.option(route, demand, now, booking["id"])
        if option["decision"] != "full":
            return Evidence(False, option["decision"], tuple(option["evidence"]["refs"]), "当前工况无法兑现预约")
        return Evidence(True, "operable", tuple(option["evidence"]["refs"]))

    def amend(self, ref, now, amount=None, end=None, authority="operator", reason="", origin=None):
        """缩减预约的出力或结束时刻。原承诺另行保存，供班次回查。"""
        row = self.get(ref)
        amount = row["amount"] if amount is None else amount
        end = row["end"] if end is None else end
        if row["state"] != "reserved":
            reject("booking-state", "只能调整有效预约")
        if end < row["end"] and end <= now:
            reject("past-window", "调整后的结束不得早于当前时刻")
        if end > row["end"]:
            reject("booking-extend", "检修改路只能缩短或保持预约，不能顺延")
        if amount < self.site.district(row["district"]).critical_minimum:
            reject("cannot-reserve", "改路后低于区域最低预约容量")
        if amount > row["amount"]:
            reject("booking-extend", "改路不能扩大原预约量")
        lower = max(now, row["start"])
        if lower >= end:
            reject("past-window", "调整后已无剩余供热时段")
        demand = Demand(row["district"], Span(lower, end), amount, amount, row["temperature"])
        route = self.route_of(row)
        check = self.option(route, demand, now, row["id"], requested=amount)
        if check["decision"] not in {"full", "partial"} or check.get("amount", 0) < amount:
            reject("cannot-reserve", "改路后的预约无法按新量兑现")
        effective_end = min(row["end"], end)
        self.db.execute(
            "UPDATE commitments SET amount=?,end=?,changed=? WHERE id=?",
            (amount, effective_end, now, ref),
        )
        self.db.execute(
            """INSERT INTO booking_changes(id,booking,maintenance,changed,previous_amount,amount,
                   previous_end,end,previous_route,route,authority,reason)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
            (f"adj-{now}-{ref}-{self.store.one('SELECT COUNT(*) AS n FROM booking_changes')['n']}",
             ref, origin, now, row["amount"], amount, row["end"], end,
             row["route"], row["route"], authority, reason),
        )
        self.store.log(now, "booking-adjusted", ref,
                       {"previous_amount": row["amount"], "amount": amount,
                        "previous_end": row["end"], "end": end,
                        "authority": authority, "reason": reason, "origin": origin})
        return self.get(ref)

    def bind_route(self, ref, route_id, now, origin=None, reason=""):
        """把尚未形成物理区间的预约改绑到另一条路径（可换同区热源）。"""
        row = self.get(ref)
        route = self.site.route_by_id(route_id)
        if route.district != row["district"]:
            reject("route-mismatch", "改绑路径须与原预约同区")
        demand = Demand(row["district"], Span(max(now, row["start"]), row["end"]),
                        row["amount"], row["amount"], row["temperature"])
        check = self.option(route, demand, now, row["id"])
        if check["decision"] not in {"full", "partial"} or check.get("amount", 0) < row["amount"]:
            reject("cannot-reserve", "目标路径无法兑现当前预约量")
        self.db.execute("UPDATE commitments SET plant=?,route=?,changed=? WHERE id=?",
                        (route.plant, route.id, now, ref))
        count = self.store.one("SELECT COUNT(*) AS n FROM booking_changes")["n"]
        self.db.execute(
            """INSERT INTO booking_changes(id,booking,maintenance,changed,previous_amount,amount,
                   previous_end,end,previous_route,route,authority,reason)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
            (f"route-{now}-{ref}-{count}", ref, origin, now, row["amount"], row["amount"],
             row["end"], row["end"], row["route"], route.id, "operator", reason),
        )
        self.store.log(now, "booking-route", ref,
                       {"previous": row["route"], "route": route.id,
                        "previous_plant": row["plant"], "plant": route.plant,
                        "origin": origin, "reason": reason})
        return self.get(ref)

    def truncate(self, ref, end, now, authority="operator", reason="", origin=None):
        """把有效预约从当前时刻起结束，保留其历史与原始承诺。"""
        row = self.get(ref)
        if row["state"] != "reserved":
            reject("booking-state", "只能收束有效预约")
        if end <= row["start"]:
            reject("window", "收束时刻须晚于预约开始")
        if end >= row["end"]:
            return row
        self.db.execute("UPDATE commitments SET end=?,changed=? WHERE id=?", (end, now, ref))
        count = self.store.one("SELECT COUNT(*) AS n FROM booking_changes")["n"]
        self.db.execute(
            """INSERT INTO booking_changes(id,booking,maintenance,changed,previous_amount,amount,
                   previous_end,end,previous_route,route,authority,reason)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
            (f"trunc-{now}-{ref}-{count}", ref, origin, now, row["amount"], row["amount"],
             row["end"], end, row["route"], row["route"], authority, reason),
        )
        self.store.log(now, "booking-truncated", ref,
                       {"previous_end": row["end"], "end": end, "authority": authority,
                        "reason": reason, "origin": origin})
        return self.get(ref)

    def replacement(self, original, source, route_id, now, end, amount,
                    authority="operator", reason="", origin=None):
        """为改路建立承接预约；原预约的原始承诺复制到新预约上。

        original 只提供区域的原始承诺；source 是承接前仍在履行的预约。
        """
        route = self.site.route_by_id(route_id)
        if route.district != original["district"]:
            reject("route-mismatch", "承接路径须与原预约同区")
        if end <= now:
            reject("window", "承接预约须有正长度")
        start = max(now, original["start"])
        if start >= end:
            reject("window", "承接预约须有正长度")
        sequence = self.store.one("SELECT COALESCE(MAX(rowid),0)+1 AS n FROM commitments")["n"]
        key = f"{original['id']}.r{sequence}"
        evidence = source.get("evidence") if isinstance(source, dict) else None
        if not isinstance(evidence, dict):
            evidence = original.get("evidence", {})
        self.db.execute(
            """INSERT INTO commitments(id,district,plant,start,end,requested,amount,
                   temperature,route,origin_route,origin_amount,origin_end,
                   state,created,changed,evidence)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,'reserved',?,?,?)""",
            (key, original["district"], route.plant, start, end, original["requested"],
             amount, original["temperature"], route.id,
             original.get("origin_route") or original["route"],
             original.get("origin_amount") or original["amount"],
             original.get("origin_end") or original["end"],
             now, now, canonical({"route": route.id, "authority": authority,
                                  "reason": reason, "origin": origin,
                                  "previous": original["id"], "source": evidence})),
        )
        count = self.store.one("SELECT COUNT(*) AS n FROM booking_changes")["n"]
        self.db.execute(
            """INSERT INTO booking_changes(id,booking,maintenance,changed,previous_amount,amount,
                   previous_end,end,previous_route,route,authority,reason)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
            (f"repl-{now}-{key}-{count}", key, origin, now, amount, amount,
             end, end, original.get("route"), route.id, authority, reason),
        )
        self.store.log(now, "booking-replacement", key,
                       {"previous": original["id"], "route": route.id, "start": start, "end": end,
                        "amount": amount, "authority": authority, "origin": origin})
        return self.get(key)

    def list(self, district=None, after=None):
        fields = []
        params = []
        if district is not None:
            self.site.district(district)
            fields.append("district=?")
            params.append(district)
        if after is not None:
            fields.append("end>?")
            params.append(after)
        where = " WHERE " + " AND ".join(fields) if fields else ""
        rows = self.store.all("SELECT * FROM commitments" + where + " ORDER BY start,id", params)
        return [self.store.decoded("commitments", row) for row in rows]

