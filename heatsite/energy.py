from __future__ import annotations

from dataclasses import dataclass
from .thermal import ThermalContext
from .model import Band, Evidence, Span, canonical, identifier, mapping, reject, text


@dataclass(frozen=True, slots=True)
class MeterWindow:
    amount: Band | None
    evidence: Evidence

    def as_dict(self):
        return {
            "amount": self.amount.pair() if self.amount else None,
            "evidence": self.evidence.as_dict(),
        }


class HeatLedger:
    def __init__(self, site, store, telemetry, control, commitments):
        self.site = site
        self.store = store
        self.db = store.db
        self.telemetry = telemetry
        self.control = control
        self.commitments = commitments
        self.thermal = ThermalContext(site, store, telemetry)

    @staticmethod
    def _gap(samples):
        return max((b["captured"] - a["captured"] for a, b in zip(samples, samples[1:])), default=0)

    def measurement(self, device, span, district):
        packets = self.telemetry.samples(device, span.start, span.end)
        samples = [row for row in packets if row["kind"] == "observation"]
        refs = tuple(row["id"] for row in samples)
        left = next((sample for sample in samples if sample["captured"] == span.start), None)
        right = next((sample for sample in reversed(samples) if sample["captured"] == span.end), None)
        if left is None or right is None:
            return MeterWindow(None, Evidence(False, "meter-anchor", refs, f"{device} 缺左端或右端读数"))
        if left["boot"] != right["boot"]:
            return MeterWindow(None, Evidence(False, "meter-reboot", refs, f"{device} 跨启动无法算累计差"))
        down = [row["id"] for row in packets if row["kind"] == "link" and row["data"]["state"] == "down"]
        predecessor = self.store.one(
            """SELECT id,data FROM packets WHERE device=? AND generation=? AND boot=? AND kind='link'
               AND captured<? ORDER BY captured DESC LIMIT 1""",
            (device, left["generation"], left["boot"], span.start),
        )
        if predecessor:
            predecessor = self.store.decoded("packets", predecessor)
            if predecessor["data"]["state"] == "down":
                down.append(predecessor["id"])
        if down:
            return MeterWindow(None, Evidence(False, "meter-link", refs + tuple(down), "账期内存在断链"))
        if self._gap(samples) > district.max_gap:
            return MeterWindow(None, Evidence(False, "meter-gap", refs, f"{device} 采样跨越最大间隔"))
        delta = right["data"]["counter"] - left["data"]["counter"]
        error = 2 * district.measurement_error
        return MeterWindow(Band(max(0, delta - error), delta + error), Evidence(True, "meter-delta", refs))

    def _expected_tokens(self, booking):
        """可接受的阀位标识。

        同一热源在本区存在多条在役路径时，只回报热源名无法判定实际管段，
        因此仅路径编号可以作为该预约的路径证据。
        """
        active = [r for r in self.site.routes_for_district(booking["district"]) if r.plant == booking["plant"]]
        if booking.get("route"):
            active = [r for r in active if r.id == booking["route"]]
            if not active:
                active = [self.site.route_by_id(booking["route"])]
        if len(active) == 1:
            return {active[0].id, active[0].plant}, active[0]
        return {r.id for r in active}, None

    def route_evidence(self, booking, district, span):
        intervals = self.store.all(
            """SELECT * FROM route_intervals WHERE district=? AND start<? AND (end IS NULL OR end>?)
               ORDER BY start""",
            (district.id, span.end, span.start),
        )
        related = tuple(ref for row in intervals for ref in (row["opened_by"], row["closed_by"]) if ref)
        valid = next(
            (r for r in intervals if r["start"] <= span.start and
                (r["end"] is None or r["end"] >= span.end) and r["booking"] == booking["id"]),
            None,
        )
        if not valid:
            return Evidence(False, "route-coverage", related, "未证同一预约路径覆盖整个账期")
        tokens, sole = self._expected_tokens(booking)
        recorded = valid.get("route")
        if recorded and recorded not in tokens:
            return Evidence(False, "route-mismatch", (valid["opened_by"],),
                            "物理路径与预约绑定的路径不同")
        if not recorded and sole is None:
            return Evidence(False, "route-unproved", (valid["opened_by"],),
                            "物理区间未记录路径，且同源有多条路径")
        if not recorded and tokens != {sole.id, sole.plant}:
            return Evidence(False, "route-unproved", (valid["opened_by"],),
                            "物理区间未记录路径")
        check = self.store.all(
            """SELECT b.ref FROM boots b WHERE b.device=? AND b.start>? AND b.start<?
               ORDER BY b.start""",
            (district.selector, span.start, span.end),
        )
        if check:
            return Evidence(False, "selector-reboot", tuple(c["ref"] for c in check), "账期内切换设备重启")
        if valid.get("selector_boot") is not None:
            left_boot = self.telemetry.boot(district.selector, span.start)
            if left_boot is None or left_boot["boot"] != valid["selector_boot"]:
                return Evidence(False, "selector-boot", (valid["opened_by"],),
                                "物理区间跨越了切换设备启动代次")
        opening, opener = self.telemetry.selector(district, span.start)
        if opening is None:
            return opener
        if not self._same_position(opening, tokens):
            return Evidence(False, "selector-state", (opening["id"],), "区间左端阀位与预约路径不符")
        support = [opening]
        for packet in self.telemetry.samples(district.selector, span.start, span.end):
            if packet["captured"] == span.end or packet["id"] == opening["id"]:
                continue
            if packet["kind"] == "link":
                if packet["data"]["state"] == "down":
                    return Evidence(False, "selector-link", (packet["id"],), "账期内切换设备断连")
                continue
            if packet["data"].get("result") == "accepted":
                continue
            if not self._same_position(packet, tokens):
                return Evidence(False, "selector-state", (packet["id"],), "区间内有异向或未稳阀位")
            support.append(packet)
        points = [o["captured"] for o in support] + [span.end]
        if max(b - a for a, b in zip(points, points[1:])) > self.site.freshness:
            return Evidence(False, "selector-gap", tuple(o["id"] for o in support), "路径存在超出有效期的观察空白")
        return Evidence(True, "route-proved", tuple(dict.fromkeys((*related, *(o["id"] for o in support)))))

    @staticmethod
    def _same_position(packet, tokens):
        return packet["data"]["settled"] and packet["data"]["position"] in tokens

    def evaluate(self, booking_id, span, now):
        booking = self.commitments.get(booking_id)
        if not Span(booking["start"], booking["end"]).contains(span):
            reject("outside-booking", "账期须包含于预约窗口")
        if span.start % self.site.step or span.end - span.start != self.site.step:
            reject("cell", "应使用配置定义的单个标准账期")
        if span.end > now:
            reject("unclosed-time", "账期还没有结束")
        district = self.site.district(booking["district"])
        route = self.route_evidence(booking, district, span)
        supply = self.measurement(district.supply_meter, span, district)
        receipt = self.measurement(district.receipt_meter, span, district)
        limit = district.maximum_loss * (span.end - span.start)
        physical = booking["amount"] * (span.end - span.start)
        result = {
            "booking": booking_id,
            "district": district.id,
            "plant": booking["plant"],
            "booking_route": booking.get("route"),
            "window": span.pair(),
            "route": route.as_dict(),
            "supply": supply.as_dict(),
            "receipt": receipt.as_dict(),
            "limit": limit,
            "booked_maximum": physical,
            "energy": None,
            "thermal": self.thermal.evaluate(booking, span),
            "loss": None,
        }
        if not route.ok:
            return {**result, "decision": "unassigned"}
        if supply.amount is None or receipt.amount is None:
            return {**result, "decision": "awaiting-meter"}
        sent = supply.amount.intersection(Band(0, physical))
        arrived = receipt.amount
        if sent is None or arrived.low > sent.high:
            return {**result, "decision": "conflict"}
        minimum_loss = max(0, sent.low - arrived.high)
        maximum_loss = sent.high - arrived.low
        result["loss"] = [minimum_loss, maximum_loss]
        if minimum_loss > limit:
            return {**result, "decision": "loss-exceeded"}
        if maximum_loss > limit:
            return {**result, "decision": "loss-uncertain"}
        result["energy"] = [max(arrived.low, sent.low - limit), min(arrived.high, sent.high)]
        return {**result, "decision": "confirmed"}

    def parse(self, raw):
        fields = mapping(raw, "账期查询", ("booking", "window"))
        return identifier(fields["booking"], "预约号"), Span.read(fields["window"])

    def sign(self, raw, now):
        data = mapping(raw, "签收", ("receipt", "booking", "window"), ("reason",))
        receipt_id = identifier(data["receipt"], "签收号")
        booking = identifier(data["booking"], "预约号")
        span = Span.read(data["window"])
        if now < span.end + self.site.lateness:
            reject("awaiting-lateness", "账期补报等待时间尚未结束")
        if self.store.one("SELECT id FROM receipts WHERE id=?", (receipt_id,)):
            reject("receipt-exists", "签收编号已存在")
        report = self.evaluate(booking, span, now)
        previous = self.store.decoded("receipts", self.store.one(
            """SELECT * FROM receipts WHERE booking=? AND start=? AND end=?
               ORDER BY revision DESC LIMIT 1""",
            (booking, *span.pair()),
        ))
        if previous is None:
            if "reason" in data:
                reject("first-receipt", "首次签收不使用更正原因")
            if report["decision"] != "confirmed":
                reject(report["decision"], "目前不足以出具首份签收")
            revision = 1
            reason = ""
        else:
            reason = text(data.get("reason"), "更正原因")
            if report == previous["body"]:
                reject("unchanged", "当前依据和签收内容均未变化")
            revision = previous["revision"] + 1
        self.db.execute(
            """INSERT INTO receipts(id,booking,start,end,revision,signed,body,reason)
               VALUES(?,?,?,?,?,?,?,?)""",
            (receipt_id, booking, *span.pair(), revision, now, canonical(report), reason),
        )
        self.store.log(now, "receipt", booking, {"id": receipt_id, "revision": revision, "decision": report["decision"]})
        return self.get(receipt_id)

    def get(self, key):
        row = self.store.decoded("receipts", self.store.one("SELECT * FROM receipts WHERE id=?", (key,)))
        if row is None:
            reject("unknown-receipt", f"没有签收 {key}")
        return row

    def list(self, booking):
        self.commitments.get(booking)
        rows = self.store.all("SELECT * FROM receipts WHERE booking=? ORDER BY start,revision", (booking,))
        return [self.store.decoded("receipts", row) for row in rows]

