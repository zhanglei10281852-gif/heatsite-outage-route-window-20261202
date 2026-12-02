from __future__ import annotations

from collections import defaultdict
from .model import Span, array, identifier, integer, mapping, reject


class ShiftDesk:
    def __init__(self, station):
        self.site = station.site
        self.store = station.store
        self.control = station.control
        self.commitments = station.commitments
        self.telemetry = station.telemetry
        self.energy = station.energy

    def handoff(self, raw, now):
        data = mapping(raw, "交班盘点", optional=("districts", "lookahead"))
        districts = data.get("districts", sorted(self.site.districts))
        districts = [identifier(v, "换热区") for v in array(districts, "区域", 100)]
        if len(set(districts)) != len(districts):
            reject("duplicate", "交班区域重复")
        next_until = now + integer(data.get("lookahead", 60), "交班查看时长", 1, 2880)
        rows = [self._handoff_district(self.site.district(id_), now, next_until) for id_ in districts]
        blockers = sum(len(row["attention"]) for row in rows)
        plants = self._plant_board(now)
        return {"site": self.site.id, "as_of": now, "until": next_until,
                "districts": rows, "blockers": blockers, "plants": plants}

    def _handoff_district(self, zone, now, next_until):
        selector, state = self.telemetry.selector(zone, now)
        transfer = self.control.active(zone.id)
        open_route = self.control.open_route(zone.id)
        attention = []
        if not state.ok:
            attention.append({"kind": "need-selector", "evidence": state.as_dict()})
        elif not selector["data"]["settled"]:
            attention.append({"kind": "moving-selector", "proof": selector["id"]})
        if transfer and transfer["state"] == "blocked":
            attention.append({"kind": "reconcile-transfer", "transfer": transfer["id"], "reason": transfer["reason"]})
        upcoming = self.store.all(
            """SELECT id,plant,start,end,amount,temperature FROM commitments
               WHERE district=? AND state='reserved' AND end>? AND start<?
               ORDER BY start,id""",
            (zone.id, now, next_until),
        )
        active = next((r for r in upcoming if r["start"] <= now), None)
        if open_route:
            owner = self.commitments.get(open_route["booking"])
            if owner["end"] <= now:
                attention.append({"kind": "physical-overrun", "booking": owner["id"], "contract_end": owner["end"]})
        if active:
            can_run = self.commitments.operable(self.commitments.get(active["id"]), now)
            if not can_run.ok:
                attention.append({"kind": "unavailable-booking", "booking": active["id"], "evidence": can_run.as_dict()})
            if not open_route or open_route["booking"] != active["id"]:
                attention.append({"kind": "booking-not-delivering", "booking": active["id"]})
        if selector and selector["data"]["settled"] and selector["data"]["position"] is not None:
            if open_route is None or selector["data"]["position"] != open_route["plant"]:
                attention.append({"kind": "unassigned-position", "proof": selector["id"]})
        return {"district": zone.id, "selector": state.as_dict(), "actual": open_route,
                "transfer": transfer, "upcoming": upcoming, "attention": attention}

    def _plant_board(self, now):
        result = []
        for plant in self.site.plants.values():
            facts, probe = self.telemetry.plant_facts(plant, now)
            active = self.store.all(
                """SELECT id,amount,district FROM commitments
                   WHERE plant=? AND state='reserved' AND start<=? AND end>?
                   ORDER BY district,id""",
                (plant.id, now, now),
            )
            overstayed = self.store.all(
                """SELECT b.id,b.amount,b.district FROM commitments b JOIN route_intervals r
                      ON b.id=r.booking WHERE b.plant=? AND b.end<=? AND r.end IS NULL ORDER BY b.id""",
                (plant.id, now),
            )
            load = sum(row["amount"] for row in active + overstayed)
            capacity = facts["capacity"][0] if facts else None
            result.append({
                "plant": plant.id, "capacity": capacity, "current_load": load,
                "guaranteed_headroom": max(0, capacity - load) if capacity is not None else None,
                "unmatched": max(0, load - capacity) if capacity is not None else None,
                "reservations": [row["id"] for row in active], "overstayed": [row["id"] for row in overstayed],
                "evidence": probe.as_dict(),
            })
        return sorted(result, key=lambda row: row["plant"])

    def statement(self, raw, now):
        raw = mapping(raw, "班次热量表", ("window",), ("district",))
        span = Span.read(raw["window"])
        if span.end > now or span.start % self.site.step or span.end % self.site.step:
            reject("report-window", "班次账期须对齐并已结束")
        if (span.end - span.start) // self.site.step > 500:
            reject("report-window", "班次至多含 500 个账期")
        district = identifier(raw["district"], "换热区") if "district" in raw else None
        if district is not None:
            self.site.district(district)
        bookings = self._report_bookings(district, span)
        index = self._latest_by_period(bookings, span)
        per_zone = defaultdict(list)
        for booking in bookings:
            per_zone[booking["district"]].extend(self._report_entries(booking, span, index, now))
        districts = []
        for zone, entries in sorted(per_zone.items()):
            entries.sort(key=lambda row: (row["window"], row["booking"]))
            districts.append(self._district_statement(zone, entries))
        return {"window": span.pair(), "as_of": now, "districts": districts}

    def _report_bookings(self, district, span):
        where = " AND district=?" if district is not None else ""
        params = (span.end, span.start) if district is None else (span.end, span.start, district)
        return self.store.all(
            """SELECT id,start,end,district FROM commitments
               WHERE state='reserved' AND start<? AND end>?""" + where + " ORDER BY start,id",
            params,
        )

    def _latest_by_period(self, bookings, span):
        ids = {b["id"] for b in bookings}
        rows = self.store.all(
            """SELECT b.* FROM receipts b WHERE start>=? AND end<=?
               ORDER BY booking,start,revision""",
            (span.start, span.end),
        )
        results = {}
        for row in rows:
            if row["booking"] in ids:
                results[(row["booking"], row["start"])] = self.store.decoded("receipts", row)
        return results

    def _report_entries(self, booking, span, index, now):
        step = self.site.step
        lower = max(booking["start"], span.start)
        upper = min(booking["end"], span.end)
        first = ((lower + step - 1) // step) * step
        end_full = (upper // step) * step
        if first > lower:
            yield self._partial_cell(booking, lower, min(first, upper))
        for t in range(first, end_full, step):
            last = index.get((booking["id"], t))
            if last:
                status = last["body"]["decision"]
                yield {"booking": booking["id"], "window": [t, t + step], "receipt": last["id"],
                       "decision": status, "energy": last["body"]["energy"], "revision": last["revision"]}
            else:
                yield {"booking": booking["id"], "window": [t, t + step], "receipt": None,
                       "decision": "awaiting-signature" if now >= t + step + self.site.lateness else "awaiting-lateness",
                       "energy": None, "revision": None}
        if end_full < upper and end_full >= first:
            yield self._partial_cell(booking, end_full, upper)

    @staticmethod
    def _partial_cell(booking, start, end):
        return {"booking": booking["id"], "window": [start, end], "receipt": None,
                "decision": "outside-standard-cell", "energy": None, "revision": None}

    @staticmethod
    def _district_statement(zone, entries):
        tally = {}
        low = high = measured_ticks = 0
        for entry in entries:
            key = entry["decision"]
            hops = entry["window"][1] - entry["window"][0]
            tally[key] = tally.get(key, 0) + hops
            if key == "confirmed":
                low += entry["energy"][0]
                high += entry["energy"][1]
                measured_ticks += hops
        return {"district": zone, "covered_ticks": measured_ticks, "ticks_by_state": tally,
                "energy": [low, high] if measured_ticks else None, "periods": entries}

