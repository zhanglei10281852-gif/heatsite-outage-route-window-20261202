from __future__ import annotations

from .model import Span, canonical, choice, identifier, integer, mapping, reject, text
import json


CATEGORIES = ("selector", "delivery", "accounting")
RESOLVED = {"selector": "position-proved", "delivery": "delivery-proved", "accounting": "accounted"}


class IncidentDesk:
    def __init__(self, station):
        self.site = station.site
        self.store = station.store
        self.db = station.store.db
        self.telemetry = station.telemetry
        self.control = station.control
        self.commitments = station.commitments
        self.energy = station.energy

    def _record(self, key):
        row = self.store.one("SELECT * FROM cases WHERE id=?", (key,))
        if row is None:
            reject("unknown-case", f"没有值守事项 {key}")
        for column in ("opened_context", "closed_context"):
            if row[column] is not None:
                row[column] = json.loads(row[column])
        return row

    def _selector_context(self, district, now):
        observation, proof = self.telemetry.selector(district, now)
        if observation is None:
            return {"flag": "unknown-position", "evidence": proof.as_dict()}
        transfer = self.control.active(district.id)
        if transfer:
            return {"flag": "transfer-pending", "transfer": transfer["id"], "state": transfer["state"],
                    "evidence": proof.as_dict()}
        actual = observation["data"]["position"]
        row = self.control.open_route(district.id)
        if not observation["data"]["settled"] or actual != (row["plant"] if row else None):
            return {"flag": "position-mismatch", "actual": actual, "expected": row["plant"] if row else None,
                    "evidence": proof.as_dict()}
        return {"flag": "position-proved", "actual": actual, "evidence": proof.as_dict()}

    def _booking(self, district, key):
        booking = self.commitments.get(identifier(key, "关联预约"))
        if booking["district"] != district.id:
            reject("case-scope", "该预约不属于所选换热区")
        return booking

    def _delivery_context(self, district, booking, now):
        active = self.control.open_route(district.id)
        if booking["state"] == "cancelled":
            return {"flag": "delivery-proved", "reason": "cancelled", "booking": booking["id"]}
        span = Span(booking["start"], booking["end"])
        if now >= span.end:
            if not active or active["booking"] != booking["id"]:
                return {"flag": "delivery-proved", "reason": "ended", "booking": booking["id"]}
            return {"flag": "overdue", "booking": booking["id"], "route": active}
        if now < span.start:
            return {"flag": "waiting-start", "booking": booking["id"], "start": span.start}
        allowed = self.commitments.operable(booking, now)
        selector = self._selector_context(district, now)
        if allowed.ok and (active and active["booking"] == booking["id"]) and selector["flag"] == "position-proved":
            return {"flag": "delivery-proved", "booking": booking["id"], "route": active,
                    "evidence": allowed.as_dict(), "selector": selector}
        return {"flag": "delivery-unproved", "booking": booking["id"], "route": active,
                "evidence": allowed.as_dict(), "selector": selector}

    def _account_context(self, district, key):
        receipt = self.energy.get(identifier(key, "关联签收"))
        self._booking(district, receipt["booking"])
        chain = self.energy.list(receipt["booking"])
        newest = next(
            item for item in reversed(chain)
            if item["start"] == receipt["start"] and item["end"] == receipt["end"]
        )
        state = newest["body"]["decision"]
        return {"flag": "accounted" if state == "confirmed" else "account-disputed",
                "receipt": newest["id"], "revision": newest["revision"],
                "decision": state, "window": [newest["start"], newest["end"]]}

    def _context(self, district, category, related, now):
        if category == "selector":
            if related is not None:
                reject("case-scope", "阀位事项按区域办理，无需关联号")
            return self._selector_context(district, now)
        if category == "delivery":
            return self._delivery_context(district, self._booking(district, related), now)
        return self._account_context(district, related)

    def open(self, raw, now):
        item = mapping(raw, "创建值守事项", ("case", "district", "category"), ("related",))
        key = identifier(item["case"], "事项号")
        zone = self.site.district(identifier(item["district"], "换热区"))
        category = choice(item["category"], "事项种类", CATEGORIES)
        related = item.get("related")
        prior = self.store.one(
            "SELECT id FROM cases WHERE district=? AND category=? AND state<>'closed'",
            (zone.id, category),
        )
        if prior:
            reject("case-open", f"已有未处理事项 {prior['id']}")
        if self.store.one("SELECT id FROM cases WHERE id=?", (key,)):
            reject("case-exists", "事项号已登记")
        context = self._context(zone, category, related, now)
        if context["flag"] == RESOLVED[category]:
            reject("case-unneeded", "当前没有该类需处理的事项")
        self.db.execute(
            """INSERT INTO cases(id,district,category,related,opened,state,opened_context)
               VALUES(?,?,?,?,?,'open',?)""",
            (key, zone.id, category, related, now, canonical(context)),
        )
        self.store.log(now, "case-open", key, context)
        return self._record(key)

    def assign(self, raw, now):
        fields = mapping(raw, "交接值守事项", ("case", "operator"), ("previous",))
        row = self._record(identifier(fields["case"], "事项号"))
        operator = identifier(fields["operator"], "值班员")
        previous = fields.get("previous")
        if previous is not None:
            previous = identifier(previous, "原值班员")
        if row["state"] == "closed" or previous != row["assigned"]:
            reject("case-assignee", "事项已关闭或原值班员不符")
        if previous == operator:
            return row
        self.db.execute("UPDATE cases SET state='assigned',assigned=? WHERE id=?", (operator, row["id"]))
        self.store.log(now, "case-assigned", row["id"], {"operator": operator, "previous": previous})
        return self._record(row["id"])

    def _owned(self, fields):
        row = self._record(identifier(fields["case"], "事项号"))
        operator = identifier(fields["operator"], "值班员")
        if row["state"] != "assigned" or row["assigned"] != operator:
            reject("case-owner", "事项须由当前值班员处理")
        return row, operator

    def note(self, raw, now, ref):
        fields = mapping(raw, "值守备注", ("case", "operator", "note"))
        row, operator = self._owned(fields)
        note = text(fields["note"], "备注")
        self.db.execute(
            "INSERT INTO case_notes VALUES(?,?,?,?,?)",
            (ref, row["id"], now, operator, note),
        )
        self.store.log(now, "case-note", row["id"], {"ref": ref, "operator": operator})
        return {"case": row["id"], "note": ref, "operator": operator}

    def close(self, raw, now):
        fields = mapping(raw, "确认事项恢复", ("case", "operator"))
        row, operator = self._owned(fields)
        zone = self.site.district(row["district"])
        category = row["category"]
        context = self._context(zone, category, row["related"], now)
        if context["flag"] != RESOLVED[category]:
            reject("case-unresolved", f"当前证据仍显示 {context['flag']}")
        self.db.execute(
            "UPDATE cases SET state='closed',closed=?,closed_context=? WHERE id=?",
            (now, canonical(context), row["id"]),
        )
        self.store.log(now, "case-closed", row["id"], {"operator": operator, "context": context})
        return self._record(row["id"])

    def query(self, raw, now):
        fields = mapping(raw, "查值守事项", ("case",), ("limit",))
        key = identifier(fields["case"], "事项号")
        limit = integer(fields.get("limit", 100), "备注上限", 1, 200)
        row = self._record(key)
        notes = self.store.all(
            "SELECT * FROM case_notes WHERE case_id=? ORDER BY time,id LIMIT ?",
            (key, limit),
        )
        if row["state"] == "closed":
            current = row["closed_context"]
        else:
            current = self._context(self.site.district(row["district"]), row["category"], row["related"], now)
        return {"case": row, "current": current, "notes": notes}

    def list(self, raw, now):
        fields = mapping(raw, "值守事项列表", optional=("district", "state", "limit"))
        district = identifier(fields["district"], "换热区") if "district" in fields else None
        if district is not None:
            self.site.district(district)
        state = choice(fields.get("state", "active"), "事项状态", ("all", "active", "closed"))
        cap = integer(fields.get("limit", 100), "最大条数", 1, 200)
        rows = self.store.all(
            """SELECT id FROM cases WHERE (? IS NULL OR district=?) AND
               (?='all' OR (?='active' AND state<>'closed') OR state=?)
               ORDER BY opened,id LIMIT ?""",
            (district, district, state, state, state, cap),
        )
        return [self._record(row["id"]) for row in rows]

