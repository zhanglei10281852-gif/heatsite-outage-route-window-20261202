from __future__ import annotations

from .model import Band, Evidence


class ThermalContext:
    def __init__(self, site, store, telemetry):
        self.site = site
        self.store = store
        self.telemetry = telemetry

    def evaluate(self, booking, span):
        plant = self.site.plant(booking["plant"])
        route = self.site.route(plant.id, booking["district"], booking.get("route"), allow_retired=True)
        first, proof = self.telemetry.current(plant.probe, span.start, plant.freshness)
        if first is None:
            return {"decision": "unknown", "available": None, "temperature": None,
                    "evidence": proof.as_dict()}
        events = self.telemetry.samples(plant.probe, span.start, span.end - 1)
        drops = [item["id"] for item in events if item["kind"] == "link" and item["data"]["state"] == "down"]
        boots = self.store.all(
            """SELECT ref FROM boots WHERE device=? AND generation=? AND start>? AND start<?
               ORDER BY start""",
            (plant.probe, first["generation"], span.start, span.end),
        )
        if drops or boots:
            evidence = Evidence(False, "plant-discontinuity", tuple(drops + [b["ref"] for b in boots]),
                                "热源账期内断连或重启")
            return {"decision": "unknown", "available": None, "temperature": None,
                    "evidence": evidence.as_dict()}
        points = [first] + [e for e in events if e["id"] != first["id"] and e["kind"] == "observation"]
        refs = tuple(p["id"] for p in points)
        captures = [p["captured"] for p in points] + [span.end]
        if max(b - a for a, b in zip(captures, captures[1:])) > plant.freshness:
            evidence = Evidence(False, "plant-gap", refs, "热源观测未覆盖全部期间")
            return {"decision": "unknown", "available": None, "temperature": None,
                    "evidence": evidence.as_dict()}
        temperatures = [Band.read(p["data"]["temperature"], "温度区间", -500, 2000) for p in points]
        delivery = Band(min(b.low for b in temperatures) - route.loss,
                        max(b.high for b in temperatures) - route.loss)
        reachable = [Band.read(p["data"]["capacity"], "出力区间") if p["data"]["state"] == "running"
                     else Band(0,0) for p in points]
        capacity = Band(min(b.low for b in reachable), max(b.high for b in reachable))
        missed = [
            p["id"] for p, temp, available in zip(points, temperatures, reachable)
            if temp.high - route.loss < booking["temperature"] or available.high < booking["amount"]
        ]
        if missed:
            decision = "below"
            evidence = Evidence(False, "plant-shortfall", tuple(missed), "有观测时段明确不足")
        elif delivery.low < booking["temperature"] or capacity.low < booking["amount"]:
            decision = "uncertain"
            evidence = Evidence(False, "plant-uncertain", refs, "工况区间不保证预约")
        else:
            decision = "met"
            evidence = Evidence(True, "plant-met", refs)
        return {"decision": decision, "available": capacity.pair(), "temperature": delivery.pair(),
                "evidence": evidence.as_dict()}

