from __future__ import annotations

from collections import defaultdict

from .model import Span, choice, identifier, integer, mapping, reject


class Diagnostics:
    def __init__(self, station):
        self.site = station.site
        self.store = station.store
        self.control = station.control
        self.telemetry = station.telemetry

    def signals(self, raw, now):
        fields = mapping(raw, "查历史报文", ("device", "window"), ("kind", "limit"))
        device = self.site.device(identifier(fields["device"], "设备"))
        span = Span.read(fields["window"])
        if span.end > now + 1 or span.end - span.start > 2880:
            reject("signal-window", "历史窗口不可超出当前时刻，至多两日")
        kind = choice(fields.get("kind", "all"), "报文类别", ("all", "observation", "link"))
        limit = integer(fields.get("limit", 120), "报文上限", 1, 500)
        by_boot = defaultdict(list)
        for packet in self.telemetry.samples(device.id, span.start, span.end - 1):
            by_boot[packet["boot"]].append(packet)
        boots = self.store.all(
            """SELECT * FROM boots WHERE device=? AND generation=? AND start<?
               ORDER BY start,boot""",
            (device.id, device.generation, span.end),
        )
        result = []
        remaining = limit
        for index, boot in enumerate(boots):
            boundary = boots[index + 1]["start"] if index + 1 < len(boots) else span.end
            if boundary <= span.start:
                continue
            all_packets = by_boot[boot["boot"]]
            chosen = [row for row in all_packets if kind in ("all", row["kind"])]
            shown = chosen[:remaining]
            remaining -= len(shown)
            result.append({
                "boot": boot["boot"], "reference": boot["ref"],
                "window": [max(boot["start"], span.start), min(boundary, span.end)],
                "missing_sequences": self._sequence_gaps(all_packets),
                "links": self._links(device.id, boot, all_packets, max(boot["start"], span.start), boundary),
                "records": shown, "truncated": len(shown) < len(chosen),
            })
        return {"device": device.id, "generation": device.generation, "window": span.pair(),
                "missing_boot_before": not result or result[0]["window"][0] > span.start, "segments": result}

    @staticmethod
    def _sequence_gaps(packets):
        gaps = []
        for previous, current in zip(packets, packets[1:]):
            if current["seq"] - previous["seq"] > 1:
                gaps.append({"seq": [previous["seq"] + 1, current["seq"]],
                             "between": [previous["id"], current["id"]]})
        return gaps

    def _links(self, device, boot, packets, lower, upper):
        before = self.store.decoded("packets", self.store.one(
            """SELECT * FROM packets WHERE device=? AND generation=? AND boot=? AND kind='link'
               AND captured<? ORDER BY captured DESC LIMIT 1""",
            (device, boot["generation"], boot["boot"], lower),
        ))
        link = before["data"]["state"] if before else "unreported"
        last_ref = before["id"] if before else None
        start = lower
        ranges = []
        for packet in packets:
            if packet["kind"] != "link":
                continue
            captured = packet["captured"]
            if start < captured:
                ranges.append({"window": [start, captured], "state": link, "ref": last_ref})
            start = captured
            link = packet["data"]["state"]
            last_ref = packet["id"]
        if start < upper:
            ranges.append({"window": [start, upper], "state": link, "ref": last_ref})
        return ranges

    def check(self, raw, now):
        fields = mapping(raw, "检查台账", optional=("district",))
        district = identifier(fields["district"], "换热区") if "district" in fields else None
        if district is not None:
            self.site.district(district)
        issues = []
        self._routing(district, issues)
        self._commands(district, now, issues)
        self._receipt_chain(district, issues)
        return {"as_of": now, "district": district, "ok": not issues, "issues": issues}

    def _routing(self, district, issues):
        zones = [district] if district else sorted(self.site.districts)
        retired_at = {}
        for entry in self.store.all("SELECT tick,detail FROM audit WHERE kind='pipe-retired' ORDER BY serial"):
            retired_at[entry["detail"]["pipe"]] = entry["tick"]
        for zone in zones:
            previous = None
            for item in self.control.intervals(zone):
                if previous is not None:
                    end = previous["end"]
                    if end is None or end > item["start"]:
                        issues.append({"kind": "route-overlap", "district": zone,
                                       "bookings": [previous["booking"], item["booking"]]})
                route = item.get("route")
                if route:
                    try:
                        resolved = self.site.route_by_id(route)
                    except Exception:
                        issues.append({"kind": "unknown-route", "district": zone,
                                       "booking": item["booking"], "route": route})
                    else:
                        for pipe in resolved.pipes:
                            if pipe in retired_at and item["start"] >= retired_at[pipe]:
                                issues.append({"kind": "retired-route-in-use", "district": zone,
                                               "booking": item["booking"], "route": route, "pipe": pipe})
                elif self._multi_route(zone):
                    issues.append({"kind": "route-unproved", "district": zone,
                                   "booking": item["booking"], "opened_by": item["opened_by"]})
                previous = item

    def _multi_route(self, district):
        plants = {}
        for route in self.site.routes_for_district(district):
            plants.setdefault(route.plant, []).append(route)
        return any(len(routes) > 1 for routes in plants.values())

    def _commands(self, district, now, issues):
        transfers = self.store.all(
            """SELECT id,state FROM transfers WHERE (? IS NULL OR district=?)
               AND state IN ('closing','opening','blocked') ORDER BY id""",
            (district, district),
        )
        for transfer in transfers:
            pending = self.store.all(
                "SELECT id,deadline,target FROM commands WHERE transfer=? AND state='pending' ORDER BY id",
                (transfer["id"],),
            )
            working = transfer["state"] in ("closing", "opening")
            if len(pending) != int(working):
                issues.append({"kind": "working-command-count", "transfer": transfer["id"],
                               "state": transfer["state"], "count": len(pending)})
            for entry in pending:
                if entry["deadline"] <= now:
                    issues.append({"kind": "pending-expired", "command": entry["id"]})
                if (transfer["state"] == "closing") != (entry["target"] is None):
                    issues.append({"kind": "pending-target", "command": entry["id"], "transfer": transfer["id"]})

    def _receipt_chain(self, district, issues):
        rows = self.store.all(
            """SELECT r.id,r.revision,r.booking,r.start,r.end FROM receipts r JOIN commitments b ON b.id=r.booking
               WHERE (? IS NULL OR b.district=?) ORDER BY r.booking,r.start,r.revision""",
            (district, district),
        )
        version = {}
        for row in rows:
            group = (row["booking"], row["start"])
            expected = version.get(group, 0) + 1
            if row["revision"] != expected or row["end"] - row["start"] != self.site.step:
                issues.append({"kind": "receipt-chain", "receipt": row["id"], "expected_rev": expected})
            version[group] = row["revision"]

