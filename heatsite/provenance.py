from __future__ import annotations

from .model import identifier, integer, mapping, reject


class Provenance:
    def __init__(self, station):
        self.store = station.store
        self.telemetry = station.telemetry
        self.control = station.control
        self.energy = station.energy
        self.commitments = station.commitments

    def trace(self, raw):
        data = mapping(raw, "追溯查询", ("kind", "id"), ("limit",))
        key = identifier(data["id"], "凭据号")
        limit = integer(data.get("limit", 120), "最大证据项", 1, 500)
        kind = data["kind"]
        if kind == "receipt":
            result = self._trace_receipt(key)
        elif kind == "transfer":
            result = self._trace_transfer(key)
        elif kind == "booking":
            result = self._trace_booking(key)
        else:
            reject("format", "可追溯 receipt、transfer 或 booking")
        refs = result.pop("observation_refs")
        found = self._observations(refs, limit)
        return {"kind": kind, "id": key, **result, **found}

    def _observations(self, refs, limit):
        ordered = list(dict.fromkeys(refs))
        entries = []
        for ref in ordered[:limit]:
            packet = self.store.decoded("packets", self.store.one("SELECT * FROM packets WHERE id=?", (ref,)))
            if packet:
                entries.append({"ref": ref, "type": "packet", "detail": packet})
                continue
            boot = self.store.one("SELECT * FROM boots WHERE ref=?", (ref,))
            entries.append({"ref": ref, "type": "boot" if boot else "missing", "detail": boot})
        return {"observations": entries, "total_observation_refs": len(ordered),
                "truncated": len(ordered) > limit}

    def _trace_receipt(self, key):
        row = self.energy.get(key)
        previous = self.energy.list(row["booking"])
        lineage = [
            {"id": r["id"], "version": r["revision"], "decision": r["body"]["decision"], "signed": r["signed"]}
            for r in previous if r["start"] == row["start"] and r["end"] == row["end"]
        ]
        body = row["body"]
        inputs = [body["route"], body["supply"]["evidence"], body["receipt"]["evidence"], body["thermal"]["evidence"]]
        refs = [ref for item in inputs for ref in item["refs"]]
        return {"receipt": row, "chain": lineage, "observation_refs": refs}

    def _trace_transfer(self, key):
        row = self.control.get(key)
        observed = list(row["proof"])
        observed.extend(cmd["observed_by"] for cmd in row["commands"] if cmd["observed_by"])
        current = self.control.open_route(row["district"])
        history = self.store.history(subject=key, limit=200)
        return {"transfer": row, "district_current": current, "history": history, "observation_refs": observed}

    def _route_proofs(self, booking):
        links = self.store.all(
            """SELECT * FROM route_intervals WHERE booking=? ORDER BY start""",
            (booking["id"],),
        )
        refs = []
        for row in links:
            refs.append(row["opened_by"])
            if row["closed_by"]:
                refs.append(row["closed_by"])
        return links, refs

    def _trace_booking(self, key):
        booking = self.commitments.get(key)
        links, refs = self._route_proofs(booking)
        refs += booking["evidence"]["evidence"]["refs"]
        transfers = self.store.all(
            "SELECT id,state,start,completed,reason FROM transfers WHERE booking=? ORDER BY start,id",
            (key,),
        )
        receipts = [
            {"id": r["id"], "version": r["revision"], "window": [r["start"], r["end"]],
             "decision": r["body"]["decision"]}
            for r in self.energy.list(key)
        ]
        return {"booking": booking, "routes": links, "transfers": transfers, "receipts": receipts,
                "observation_refs": refs}

