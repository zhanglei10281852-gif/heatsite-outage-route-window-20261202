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


class Commitments:
    def __init__(self, site, store, telemetry):
        self.site = site
        self.store = store
        self.db = store.db
        self.telemetry = telemetry

    def parse_demand(self, raw, now):
        item = mapping(raw, "需求", ("district", "window", "requested", "minimum", "temperature"))
        district = self.site.district(identifier(item["district"], "换热区"))
        window = Span.read(item["window"])
        if window.start < now:
            reject("past-window", "不得从过去开始预留新供热")
        if window.end - window.start > 2880:
            reject("window", "单项预约最多覆盖两日")
        requested = integer(item["requested"], "申请功率", district.critical_minimum)
        minimum = integer(item["minimum"], "接受的最低功率", district.critical_minimum, requested)
        return Demand(
            district.id,
            window,
            requested,
            minimum,
            integer(item["temperature"], "最低供温", district.minimum_temperature, 2000),
        )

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
            """SELECT id,district,plant,start,end,amount FROM commitments
               WHERE state='reserved' AND end>? AND start<? AND id IS NOT ?
               ORDER BY start,id""",
            (window.start, window.end, excluded),
        )

    def _physical_hold(self, route, excluded, at):
        rows = self.store.all(
            """SELECT b.id,b.district,b.plant,b.amount,b.end FROM route_intervals r
                 JOIN commitments b ON b.id=r.booking
               WHERE r.end IS NULL AND b.id IS NOT ? AND b.end<=? ORDER BY b.id""",
            (excluded, at),
        )
        unsure = self.store.all(
            """SELECT b.id,b.plant,b.district,b.amount,b.end FROM transfers t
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
            old = self.site.route(row["plant"], row["district"])
            if old.plant == route.plant:
                units.setdefault(f"plant/{route.plant}", []).append(row)
            for pipe in set(old.pipes).intersection(route.pipes):
                units.setdefault(f"pipe/{pipe}", []).append(row)
        return units

    def _limits(self, route, plant_capacity, window, excluded, now):
        limits = {f"plant/{route.plant}": plant_capacity}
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
                candidate = self.site.route(row["plant"], row["district"])
                if candidate.plant == route.plant:
                    current[f"plant/{route.plant}"][row["id"]] = row["amount"]
                for pipe in set(candidate.pipes).intersection(route.pipes):
                    current[f"pipe/{pipe}"][row["id"]] = row["amount"]
            for resource, held in self._physical_hold(route, excluded, tick).items():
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

    def option(self, route, demand, now, excluded=None):
        plant = self.site.plant(route.plant)
        facts, evidence = self.telemetry.plant_facts(plant, now)
        result = {"plant": route.plant, "district": route.district, "evidence": evidence.as_dict()}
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
        decision = "full" if avail >= demand.requested else "partial"
        return {**result, "decision": decision, "amount": min(avail, demand.requested)}

    def quote(self, raw, now):
        demand = self.parse_demand(raw, now)
        prior = self.conflict(demand.district, demand.window)
        if prior:
            return {"decision": "overlap", "conflict": prior, "options": []}
        options = [self.option(route, demand, now) for route in self.site.candidates(demand.district)]
        viable = sorted(
            (o for o in options if o["decision"] in {"full", "partial"}),
            key=lambda o: (-o["amount"], o["plant"]),
        )
        return {"decision": viable[0]["decision"] if viable else "unavailable", "options": options,
                "suggestion": viable[0]["plant"] if viable else None}

    def reserve(self, raw, now):
        item = mapping(raw, "供热预约", ("booking", "demand"), ("plant",))
        ref = identifier(item["booking"], "预约号")
        if self.store.one("SELECT id FROM commitments WHERE id=?", (ref,)):
            reject("booking-exists", f"预约号已存在 {ref}")
        demand = self.parse_demand(item["demand"], now)
        quote = self.quote(item["demand"], now)
        if quote["decision"] == "overlap":
            reject("overlap", f"与同区预约 {quote['conflict']['id']} 重叠")
        selected = item.get("plant", quote["suggestion"])
        if selected is None:
            reject("cannot-reserve", "没有满足最低出力和温度的路径")
        route = self.site.route(identifier(selected, "指定热源"), demand.district)
        result = next(o for o in quote["options"] if o["plant"] == route.plant)
        if result["decision"] not in {"full", "partial"}:
            reject("cannot-reserve", f"{selected} 当前不可预留：{result['decision']}")
        self.db.execute(
            """INSERT INTO commitments(id,district,plant,start,end,requested,amount,
                   temperature,state,created,changed,evidence) VALUES(?,?,?,?,?,?,?,?,'reserved',?,?,?)""",
            (ref, demand.district, route.plant, *demand.window.pair(), demand.requested,
             result["amount"], demand.temperature, now, now, canonical(result)),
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
        route = self.site.route(booking["plant"], booking["district"])
        option = self.option(route, demand, now, booking["id"])
        if option["decision"] != "full":
            return Evidence(False, option["decision"], tuple(option["evidence"]["refs"]), "当前工况无法兑现预约")
        return Evidence(True, "operable", tuple(option["evidence"]["refs"]))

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

