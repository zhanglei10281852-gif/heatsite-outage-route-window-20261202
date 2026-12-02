from __future__ import annotations

from contextlib import contextmanager

from .commitments import Commitments
from .control import Control
from .energy import HeatLedger
from .operations import ShiftDesk
from .provenance import Provenance
from .incidents import IncidentDesk
from .forecast import CapacityBoard
from .diagnostics import Diagnostics
from .maintenance import MaintenanceDesk
from .model import array, canonical, identifier, integer, mapping, reject
from .site import Site
from .store import Store
from .telemetry import Telemetry


class Station:
    @staticmethod
    def install(path, configuration, tick=0):
        site = Site(configuration)
        tick = integer(tick, "初始时刻")
        store = Store(path)
        try:
            store.create(site.id, configuration, tick)
        finally:
            store.close()
        return {"site": site.id, "tick": tick}

    def __init__(self, path):
        self.store = Store(path)
        try:
            self.site = Site(self.store.configuration())
        except BaseException:
            self.store.close()
            raise
        self.telemetry = Telemetry(self.site, self.store)
        self.commitments = Commitments(self.site, self.store, self.telemetry)
        self.control = Control(self.site, self.store, self.telemetry, self.commitments)
        self.energy = HeatLedger(self.site, self.store, self.telemetry, self.control, self.commitments)
        self.shift = ShiftDesk(self)
        self.provenance = Provenance(self)
        self.incidents = IncidentDesk(self)
        self.diagnostics = Diagnostics(self)
        self.capacity_board = CapacityBoard(self)
        self.maintenance = MaintenanceDesk(self)
        self._actions = {
            "boot": self._boot,
            "packet": self._packet,
            "reserve": self._reserve,
            "cancel": self._cancel,
            "transfer": self._transfer,
            "recover": self._recover,
            "sign": self._sign,
            "tick": self._advance,
            "isolate": self._isolate,
            "open-case": self._open_case,
            "assign-case": self._assign_case,
            "note-case": self._note_case,
            "close-case": self._close_case,
            "pipe": self._pipe,
            "route": self._route,
            "retire-pipe": self._retire_pipe,
            "maintenance": self._maintenance_open,
            "stage-maintenance": self._stage_maintenance,
            "adjust-booking": self._adjust_booking,
            "extend-maintenance": self._extend_maintenance,
            "defer-maintenance": self._defer_maintenance,
            "resume-maintenance": self._resume_maintenance,
            "cancel-maintenance": self._cancel_maintenance,
            "request-permit": self._request_permit,
            "start-maintenance": self._start_maintenance,
            "finish-maintenance": self._finish_maintenance,
            "restore-maintenance": self._restore_maintenance,
        }

    def close(self):
        self.store.close()

    @classmethod
    @contextmanager
    def opened(cls, path):
        service = cls(path)
        try:
            yield service
        finally:
            service.close()

    def submit(self, raw):
        with self.store.transaction():
            return self._submit(raw)

    def submit_many(self, raw):
        operations = array(raw, "操作批次", 1000)
        with self.store.transaction():
            return [self._submit(operation) for operation in operations]

    def _submit(self, raw):
        operation = mapping(raw, "操作", ("id", "kind", "now", "body"))
        ref = identifier(operation["id"], "操作号")
        name = identifier(operation["kind"], "操作类型")
        moment = integer(operation["now"], "接收时刻")
        action = self._actions.get(name)
        if action is None:
            reject("unknown-action", f"未知操作 {name}")
        old = self.store.operation(ref)
        if old:
            if canonical(old["payload"]) != canonical(operation):
                reject("operation-conflict", "同一操作号不能代表不同请求")
            return {"id": ref, "duplicate": True, "result": old["result"]}
        if moment < self.store.current_tick():
            reject("backdated", "接收时刻不能倒退，补报请保留采集时间")
        self.store.set_tick(moment)
        expired = self.control.expire(moment)
        result = action(operation["body"], moment, ref)
        answer = {"kind": name, "tick": moment, "expired_commands": expired, "value": result}
        self.store.record_operation(ref, moment, operation, answer)
        return {"id": ref, "duplicate": False, "result": answer}

    def _boot(self, body, now, ref):
        boot = self.telemetry.start(body, now, ref)
        boot["interrupted"] = self.control.reboot(boot["device"], boot["boot"], now)
        return boot

    def _packet(self, body, now, ref):
        report, is_new = self.telemetry.receive(ref, body, now)
        response = {"packet": report, "new": is_new}
        if is_new:
            response["transfer"] = self.control.observation(report, now)
        return response

    def _reserve(self, body, now, ref):
        return self.commitments.reserve(body, now)

    def _cancel(self, body, now, ref):
        return self.commitments.cancellation(body, now)

    def _transfer(self, body, now, ref):
        guard = self._maintenance_guard(body, now)
        if guard is not None:
            reject("maintenance-lock", f"路径经过检修管段 {guard['pipe']}（{guard['id']}）")
        return self.control.begin(body, now)

    def _recover(self, body, now, ref):
        return self.control.recover(body, now)

    def _sign(self, body, now, ref):
        return self.energy.sign(body, now)

    def _isolate(self, body, now, ref):
        return self.control.isolate(body, now)

    def _open_case(self, body, now, ref):
        return self.incidents.open(body, now)

    def _assign_case(self, body, now, ref):
        return self.incidents.assign(body, now)

    def _note_case(self, body, now, ref):
        return self.incidents.note(body, now, ref)

    def _close_case(self, body, now, ref):
        return self.incidents.close(body, now)

    def _maintenance_guard(self, body, now):
        data = mapping(body, "换路申请", ("transfer", "booking"), ("target_route",))
        booking = self.commitments.get(identifier(data["booking"], "预约"))
        route = self.commitments.route_of(booking)
        if "target_route" in data:
            route = self.site.route_by_id(identifier(data["target_route"], "目标路径"))
        from .model import Span
        return self.maintenance.pipe_guard(route, Span(now, booking["end"]))

    def _pipe(self, body, now, ref):
        data = mapping(body, "新增管段", ("pipe",))
        pipe = self.site.add_pipe(data["pipe"])
        self._save_site(now, "pipe-added", pipe.id, {"capacity": pipe.capacity})
        return self.site.route_view_pipe(pipe)

    def _route(self, body, now, ref):
        data = mapping(body, "新增路径", ("route",))
        route = self.site.add_route(data["route"])
        self._save_site(now, "route-added", route.id,
                        {"plant": route.plant, "district": route.district,
                         "pipes": list(route.pipes), "loss": route.loss, "capacity": route.capacity})
        return self.site.route_view(route)

    def _retire_pipe(self, body, now, ref):
        data = mapping(body, "停用管段", ("pipe",))
        pipe = self.site.retire_pipe(identifier(data["pipe"], "管段"))
        self._save_site(now, "pipe-retired", pipe.id, {})
        return {"pipe": pipe.id, "decommissioned": sorted(self.site.decommissioned)}

    def _save_site(self, now, kind, subject, detail):
        config = self.site.configuration()
        self.store.db.execute("UPDATE station SET configuration=? WHERE singleton=1",
                              (canonical(config),))
        self.store.log(now, kind, subject, detail)

    def _maintenance_open(self, body, now, ref):
        return self.maintenance.submit(body, now)

    def _stage_maintenance(self, body, now, ref):
        return self.maintenance.stage(body, now)

    def _adjust_booking(self, body, now, ref):
        return self.maintenance.adjust(body, now)

    def _extend_maintenance(self, body, now, ref):
        return self.maintenance.extend(body, now)

    def _defer_maintenance(self, body, now, ref):
        return self.maintenance.defer(body, now)

    def _resume_maintenance(self, body, now, ref):
        return self.maintenance.resume(body, now)

    def _cancel_maintenance(self, body, now, ref):
        return self.maintenance.cancel(body, now)

    def _request_permit(self, body, now, ref):
        return self.maintenance.request(body, now)

    def _start_maintenance(self, body, now, ref):
        return self.maintenance.start(body, now)

    def _finish_maintenance(self, body, now, ref):
        return self.maintenance.finish(body, now)

    def _restore_maintenance(self, body, now, ref):
        return self.maintenance.restore(body, now)

    @staticmethod
    def _advance(body, now, ref):
        mapping(body, "推进站点时钟")
        return {"current": now}

    def query(self, name, raw):
        with self.store.transaction(write=False):
            now = self.store.current_tick()
            readers = {
                "quote": self._quote,
                "station": self._station,
                "district": self._district,
                "device": self._device,
                "transfer": self._lookup_transfer,
                "calendar": self._calendar,
                "energy": self._energy,
                "receipt": self._receipt,
                "receipts": self._receipts,
                "commands": self._commands,
                "history": self._history,
            }
            readers.update({
                "handoff": self.shift.handoff,
                "statement": self.shift.statement,
                "trace": self._trace,
                "case": self.incidents.query,
                "cases": self.incidents.list,
                "signals": self.diagnostics.signals,
                "check": self.diagnostics.check,
                "forecast": self.capacity_board.forecast,
                "windows": self.capacity_board.window_limits,
                "maintenance": self.maintenance.query,
                "maintenances": self.maintenance.list,
                "permit": self.maintenance.permit,
                "routes": self._routes,
                "statement": self.shift.statement,
            })
            reader = readers.get(name)
            if reader is None:
                reject("unknown-query", f"未知查询 {name}")
            return reader(raw, now)

    def _routes(self, raw, now):
        fields = mapping(raw, "路径查询", optional=("district", "plant"))
        district = identifier(fields["district"], "换热区") if "district" in fields else None
        plant = identifier(fields["plant"], "热源") if "plant" in fields else None
        result = []
        for route in sorted(self.site.routes.values(), key=lambda r: r.id):
            if district is not None and route.district != district:
                continue
            if plant is not None and route.plant != plant:
                continue
            result.append({**self.site.route_view(route),
                           "token": self.site.route_token(route),
                           "retired": any(p in self.site.decommissioned for p in route.pipes)})
        return {"routes": result,
                "pipes": [{"id": p.id, "capacity": p.capacity,
                           "retired": p.id in self.site.decommissioned}
                          for p in sorted(self.site.pipes.values(), key=lambda p: p.id)],
                "districts": sorted(self.site.districts)}

    def _trace(self, raw, now):
        fields = mapping(raw, "追溯查询", ("kind",), ("id", "limit"))
        if fields["kind"] in ("maintenance", "permit"):
            return self.maintenance.trace(raw, now)
        return self.provenance.trace(raw)

    def _quote(self, raw, now):
        return self.commitments.quote(raw, now)

    def _station(self, raw, now):
        mapping(raw, "站点查询")
        return {
            "site": self.site.id,
            "now": now,
            "plants": sorted(self.site.plants),
            "districts": sorted(self.site.districts),
            "step": self.site.step,
            "commands_waiting": self.store.one("SELECT COUNT(*) AS n FROM commands WHERE state='pending'")["n"],
        }

    def _district(self, raw, now):
        fields = mapping(raw, "区域查询", ("district",))
        district = self.site.district(identifier(fields["district"], "换热区"))
        intervals = self.control.intervals(district.id)
        selector = self.telemetry.inspect(district.selector, now)
        booking = next(
            (row for row in self.commitments.list(district=district.id, after=now)
             if row["state"] == "reserved" and row["start"] <= now),
            None,
        )
        open_route = self.control.open_route(district.id)
        if not selector["evidence"]["ok"] or not selector["observation"]["data"]["settled"]:
            state = "unknown"
        elif open_route and selector["observation"]["data"]["position"] != open_route["plant"]:
            state = "unassigned"
        elif open_route and booking and booking["id"] == open_route["booking"]:
            state = "delivering" if self.commitments.operable(booking, now).ok else "degraded"
        elif open_route:
            state = "overdue"
        elif selector["observation"]["data"]["position"] is not None:
            state = "unassigned"
        else:
            state = "isolated"
        return {
            "district": district.id,
            "booking": booking,
            "selector": selector,
            "transfer": self.control.active(district.id),
            "intervals": intervals,
            "supply_state": state,
        }

    def _device(self, raw, now):
        fields = mapping(raw, "设备查询", ("device",))
        return self.telemetry.inspect(identifier(fields["device"], "设备"), now)

    def _lookup_transfer(self, raw, now):
        fields = mapping(raw, "换源查询", ("transfer",))
        return self.control.get(identifier(fields["transfer"], "换源号"))

    def _calendar(self, raw, now):
        fields = mapping(raw, "预约列表", optional=("district", "after"))
        district = identifier(fields["district"], "换热区") if "district" in fields else None
        after = integer(fields["after"], "过滤时刻") if "after" in fields else None
        return self.commitments.list(district, after)

    def _energy(self, raw, now):
        booking, span = self.energy.parse(raw)
        return self.energy.evaluate(booking, span, now)

    def _receipt(self, raw, now):
        fields = mapping(raw, "查签收", ("receipt",))
        return self.energy.get(identifier(fields["receipt"], "签收号"))

    def _receipts(self, raw, now):
        fields = mapping(raw, "查签收链", ("booking",))
        return self.energy.list(identifier(fields["booking"], "预约号"))

    def _commands(self, raw, now):
        fields = mapping(raw, "待执行指令", optional=("device",))
        if "device" in fields:
            device = self.site.device(identifier(fields["device"], "设备"))
            return self.store.all(
                """SELECT * FROM commands WHERE state='pending' AND deadline>? AND device=?
                   ORDER BY issued,id""",
                (now, device.id),
            )
        return self.store.all(
            "SELECT * FROM commands WHERE state='pending' AND deadline>? ORDER BY issued,id", (now,),
        )

    def _history(self, raw, now):
        fields = mapping(raw, "审计查询", optional=("subject", "since", "limit"))
        subject = identifier(fields["subject"], "审计对象") if "subject" in fields else None
        since = integer(fields.get("since", 0), "起始序号")
        limit = integer(fields.get("limit", 100), "最大条数", 1, 200)
        return self.store.history(subject, since, limit)

