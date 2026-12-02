from __future__ import annotations

from collections import defaultdict
from .model import Span, identifier, integer, mapping, reject


class CapacityBoard:
    def __init__(self, station):
        self.site = station.site
        self.store = station.store
        self.commitments = station.commitments
        self.telemetry = station.telemetry

    def forecast(self, raw, now):
        data = mapping(raw, "容量盘点", ("window",), ("plant",))
        span = Span.read(data["window"])
        if span.start < now or span.end - span.start > 2880:
            reject("forecast-window", "容量盘点只查看当前及以后两日内的时段")
        only = self.site.plant(identifier(data["plant"], "热源")) if "plant" in data else None
        bookings = self._commitments(span)
        holds = self._overdue_candidates(span)
        edges = self._boundaries(span, bookings, holds)
        sources = [only] if only else sorted(self.site.plants.values(), key=lambda item: item.id)
        conditions = self._facts(sources, now)
        result = []
        for left, right in zip(edges, edges[1:]):
            current = [b for b in bookings if b["start"] <= left < b["end"]]
            pending = [hold for hold in holds if hold["end"] <= left]
            budget = self._group_loads(current, pending)
            entry = self._describe_slice(Span(left,right), budget, conditions, only)
            result.append(entry)
        return {"window": span.pair(), "observed_at": now, "segments": result,
                "uncertain_beyond_current_observation": True}

    def _commitments(self, span):
        return self.store.all(
            """SELECT * FROM commitments WHERE state='reserved' AND end>? AND start<?
               ORDER BY start,end,id""",
            (span.start,span.end),
        )

    def _overdue_candidates(self, span):
        occupied = self.store.all(
            """SELECT b.*,r.opened_by AS proof FROM route_intervals r JOIN commitments b ON r.booking=b.id
               WHERE r.end IS NULL AND b.end<? ORDER BY b.end,b.id""",
            (span.end,),
        )
        result = {b["id"]: {**b,"hold":"physical"} for b in occupied}
        for row in self.store.all(
            """SELECT b.*, t.id AS proof FROM transfers t JOIN commitments b ON b.id=t.booking
               WHERE t.state IN ('opening','blocked') AND t.target IS NOT NULL AND b.end<?
                 AND EXISTS(SELECT 1 FROM commands c WHERE c.transfer=t.id AND c.target IS NOT NULL
                     AND c.state IN ('pending','unknown','proved'))
               ORDER BY b.end,b.id""",
            (span.end,),
        ):
            result.setdefault(row["id"], {**row,"hold":"unresolved-command"})
        return sorted(result.values(),key=lambda row:(row["end"],row["id"]))

    @staticmethod
    def _boundaries(span, bookings, holds):
        edges = {span.start,span.end}
        for booking in bookings:
            edges.add(max(span.start,booking["start"]))
            edges.add(min(span.end,booking["end"]))
        for hold in holds:
            edges.add(max(span.start,hold["end"]))
        return sorted(edges)

    def _facts(self, sources, now):
        data = {}
        for plant in sources:
            facts, evidence = self.telemetry.plant_facts(plant, now)
            data[plant.id] = {
                "name": plant.id,
                "capacity_lower": facts["capacity"][0] if facts else None,
                "capacity_upper": facts["capacity"][1] if facts else None,
                "temperatures": facts["temperature"] if facts else None,
                "evidence": evidence.as_dict(),
            }
        return data

    def _group_loads(self, bookings, pending):
        values = defaultdict(dict)
        for row in bookings + pending:
            route = self.site.route(row["plant"], row["district"], row.get("route"), allow_retired=True)
            item = {"booking":row["id"],"district":row["district"],"plant":row["plant"],
                    "route":route.id,"pipes":list(route.pipes),"amount":row["amount"],
                    "kind":row.get("hold","reservation"),
                    "required_temperature":row["temperature"],"path_loss":route.loss}
            for dimension in ("plant/" + route.plant, "route/" + route.id,
                              *("pipe/" + p for p in route.pipes)):
                values[dimension][row["id"]] = item
        return values

    def _describe_slice(self, span, budget, conditions, only):
        plants = []
        pipes = []
        for plant, fact in conditions.items():
            current = list(budget["plant/"+plant].values())
            value = self._resource(f"plant/{plant}", current, fact["capacity_lower"], fact["capacity_upper"])
            value["heat_evidence"] = fact["evidence"]
            value["temperature_risk"] = self._temperatures(current, fact["temperatures"])
            plants.append(value)
        selected = {p for route in self.site.routes.values() if only is None or route.plant == only.id
                    for p in route.pipes}
        for pipe in sorted(selected):
            current = list(budget["pipe/"+pipe].values())
            bound = self.site.pipes[pipe].capacity
            pipes.append(self._resource(f"pipe/{pipe}",current,bound,bound))
        return {"window":span.pair(),"sources":plants,"pipes":pipes}

    @staticmethod
    def _resource(dimension, references, lower, upper):
        load = sum(item["amount"] for item in references)
        if lower is None:
            decision = "unknown"
        elif load <= lower:
            decision = "fits"
        elif load <= upper:
            decision = "may-exceed"
        else:
            decision = "exceeds"
        return {"resource":dimension,"load":load,"decision":decision,
                "capacity":[lower,upper] if lower is not None else None,
                "reserve":[max(0,lower-load), max(0,upper-load)] if lower is not None else None,
                "participants": sorted(references,key=lambda item:item["booking"])}

    @staticmethod
    def _temperatures(bookings, observations):
        risks = []
        for row in bookings:
            if row["kind"] != "reservation":
                continue
            threshold = row["required_temperature"]
            if observations is None:
                risks.append({"booking":row["booking"],"decision":"unknown"})
                continue
            low, high = [temperature - row["path_loss"] for temperature in observations]
            if low >= threshold:
                continue
            risks.append({"booking":row["booking"],"decision":"below" if high < threshold else "may-be-below",
                          "available":[low,high],"required":threshold})
        return risks

    def window_limits(self, raw, now):
        data = mapping(raw, "可预约时段查验", ("district", "duration", "span", "power", "temperature"),
                       ("minimum", "limit"))
        district = self.site.district(identifier(data["district"], "换热区"))
        horizon = Span.read(data["span"])
        if horizon.start < now or horizon.end - horizon.start > 1440:
            reject("forecast-window", "查验范围须处于当前以后一天内的长度")
        run = integer(data["duration"], "每次需要的时长", 1, horizon.end-horizon.start)
        power = integer(data["power"], "需要的出力", district.critical_minimum)
        minimum = integer(data.get("minimum", power), "最低准入出力", district.critical_minimum, power)
        temperature = integer(data["temperature"], "最低温度", district.minimum_temperature, 2000)
        limit = integer(data.get("limit",60), "输出条数上限", 1, 200)
        bounds = self._boundaries(horizon,self._commitments(horizon),self._overdue_candidates(horizon))
        candidates = sorted(set(bounds) | {t-run for t in bounds if t-run >= horizon.start})
        output = []
        for start in candidates:
            if start + run > horizon.end:
                continue
            window = (start,start+run)
            item = self.commitments.quote({"district":district.id,"window":list(window),"requested":power,
                                            "minimum":minimum,"temperature":temperature},now)
            if item["decision"] in {"full","partial"}:
                output.append({"window":list(window),"quote":item})
        return {"district":district.id,"choices":output[:limit],"total":len(output),"as_of":now}

