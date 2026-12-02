from __future__ import annotations

from dataclasses import dataclass
from .model import Band, array, identifier, integer, mapping, reject


@dataclass(frozen=True, slots=True)
class Device:
    id: str
    generation: int
    role: str
    owner: str


@dataclass(frozen=True, slots=True)
class Plant:
    id: str
    probe: str
    capacity: int
    temperature: Band
    freshness: int


@dataclass(frozen=True, slots=True)
class District:
    id: str
    selector: str
    supply_meter: str
    receipt_meter: str
    minimum_temperature: int
    measurement_error: int
    maximum_loss: int
    max_gap: int
    critical_minimum: int
    maximum_outage: int = 0


@dataclass(frozen=True, slots=True)
class Pipe:
    id: str
    capacity: int


@dataclass(frozen=True, slots=True)
class Route:
    id: str
    plant: str
    district: str
    pipes: tuple[str, ...]
    loss: int
    capacity: int


class Site:
    def __init__(self, raw):
        data = mapping(raw, "站点", ("site", "clock", "plants", "districts", "pipes", "routes", "devices"))
        self.id = identifier(data["site"], "站点编号")
        clock = mapping(data["clock"], "时钟", ("step", "freshness", "command_ttl", "lateness"))
        self.step = integer(clock["step"], "分段步长", 1, 1440)
        self.freshness = integer(clock["freshness"], "状态有效期", 1, 1440)
        self.command_ttl = integer(clock["command_ttl"], "命令时限", 1, 1440)
        self.lateness = integer(clock["lateness"], "账期等待", 0, 1440)
        self.plants = self._indexed(data["plants"], self._plant, "热源")
        self.districts = self._indexed(data["districts"], self._district, "换热区")
        self.pipes = self._indexed(data["pipes"], self._pipe, "管段")
        self.decommissioned = {p.id for p in self.pipes.values() if data["pipes"] and
                               any(item.get("retired") and item["id"] == p.id
                                   for item in data["pipes"] if isinstance(item, dict))}
        self.devices = self._indexed(data["devices"], self._device, "设备")
        self.routes = {}
        order = {}
        for raw_route in array(data["routes"], "供热路径"):
            provisional = self._route(raw_route)
            key = (provisional.plant, provisional.district, provisional.id)
            if key in self.routes:
                reject("route", f"重复路径 {key}")
            if any(set(existing.pipes) == set(provisional.pipes)
                   for existing in self.routes_for(provisional.plant, provisional.district,
                                                   include_retired=True)):
                reject("route", f"重复路径 {key}")
            self.routes[key] = provisional
        self._verify_bindings()
        self._verify_routes()

    @staticmethod
    def _indexed(values, reader, field):
        result = {}
        for item in array(values, field):
            converted = reader(item)
            if converted.id in result:
                reject("duplicate", f"{field} 编号重复 {converted.id}")
            result[converted.id] = converted
        if not result:
            reject("format", f"{field} 至少需要一条")
        return result

    def _plant(self, raw):
        data = mapping(raw, "热源", ("id", "probe", "capacity", "temperature"), ("freshness",))
        return Plant(
            identifier(data["id"], "热源"),
            identifier(data["probe"], "探头"),
            integer(data["capacity"], "热源容量", 1),
            Band.read(data["temperature"], "热源温区", -500, 2000),
            integer(data.get("freshness", self.freshness), "热源有效期", 1, 1440),
        )

    @staticmethod
    def _district(raw):
        data = mapping(raw, "换热区", (
            "id", "selector", "supply_meter", "receipt_meter", "minimum_temperature",
            "measurement_error", "maximum_loss", "max_gap", "critical_minimum",
        ), ("maximum_outage",))
        return District(
            identifier(data["id"], "换热区"),
            identifier(data["selector"], "切换装置"),
            identifier(data["supply_meter"], "出端表"),
            identifier(data["receipt_meter"], "收端表"),
            integer(data["minimum_temperature"], "最低温度", -500, 2000),
            integer(data["measurement_error"], "每端误差"),
            integer(data["maximum_loss"], "每刻最大损失"),
            integer(data["max_gap"], "计量最大间隔", 1, 1440),
            integer(data["critical_minimum"], "最低预约容量", 1),
            integer(data.get("maximum_outage", 0), "允许中断时长", 0, 2880),
        )

    @staticmethod
    def _pipe(raw):
        data = mapping(raw, "管段", ("id", "capacity"), ("retired",))
        return Pipe(identifier(data["id"], "管段"), integer(data["capacity"], "管段容量", 1))

    @staticmethod
    def _device(raw):
        data = mapping(raw, "设备", ("id", "generation", "role", "owner"))
        return Device(
            identifier(data["id"], "设备"),
            integer(data["generation"], "装位代次", 1),
            identifier(data["role"], "设备角色"),
            identifier(data["owner"], "设备归属"),
        )

    def _route(self, raw):
        data = mapping(raw, "路径", ("plant", "district", "pipes", "loss", "capacity"), ("id",))
        plant = identifier(data["plant"], "热源")
        district = identifier(data["district"], "换热区")
        pipes = tuple(identifier(i, "管段") for i in array(data["pipes"], "路径管段", 24))
        if not pipes or len(set(pipes)) != len(pipes):
            reject("route", "路径需包含不同的管段")
        if "id" in data:
            route_id = identifier(data["id"], "路径编号")
        else:
            existing = [key[2] for key in getattr(self, "routes", {}) if key[:2] == (plant, district)]
            route_id = identifier(f"{plant}-{district}-{len(existing) + 1}", "路径编号")
        return Route(
            route_id,
            plant,
            district,
            pipes,
            integer(data["loss"], "温降", 0, 2500),
            integer(data["capacity"], "路径容量", 1),
        )

    def parse_pipe(self, raw) -> Pipe:
        return self._pipe(raw)

    def parse_route(self, raw) -> Route:
        return self._route(raw)

    def _verify_bindings(self):
        bindings = {}
        for plant in self.plants.values():
            self._bind(bindings, plant.probe, plant.id, "plant")
        for zone in self.districts.values():
            self._bind(bindings, zone.selector, zone.id, "selector")
            self._bind(bindings, zone.supply_meter, zone.id, "supply_meter")
            self._bind(bindings, zone.receipt_meter, zone.id, "receipt_meter")
        excess = self.devices.keys() - bindings.keys()
        if excess:
            reject("device", f"未绑定设备 {sorted(excess)}")

    def _bind(self, bindings, device_id, owner, role):
        device = self.devices.get(device_id)
        if device is None or device.owner != owner or device.role != role:
            reject("device", f"{owner} 需要匹配的 {role} 设备 {device_id}")
        if device_id in bindings:
            reject("device", f"设备重复绑定 {device_id}")
        bindings[device_id] = owner

    def _check_route(self, route):
        plant = self.plant(route.plant)
        zone = self.district(route.district)
        if any(name not in self.pipes for name in route.pipes):
            reject("route", f"{route.plant}/{route.district}/{route.id} 有未知管段")
        if any(name in self.decommissioned for name in route.pipes):
            reject("route", f"{route.plant}/{route.district}/{route.id} 使用已停用管段")
        if min(plant.capacity, route.capacity, *(self.pipes[p].capacity for p in route.pipes)) < zone.critical_minimum:
            reject("route", f"{route.plant}/{route.district}/{route.id} 路径不足以保障区域最低预约")
        if plant.temperature.high - route.loss < zone.minimum_temperature:
            reject("route", f"{route.plant}/{route.district}/{route.id} 即使满温也无法支持")

    def _verify_routes(self):
        served = set()
        used = set()
        for route in self.routes.values():
            self._check_route(route)
            served.add(route.district)
            used.add(route.plant)
        if set(self.districts) != served or set(self.plants) != used:
            reject("route", "每个换热区及热源至少需要一条有效路径")

    def plant(self, key: str) -> Plant:
        if key not in self.plants:
            reject("unknown-plant", f"未知热源 {key}")
        return self.plants[key]

    def district(self, key: str) -> District:
        if key not in self.districts:
            reject("unknown-district", f"未知换热区 {key}")
        return self.districts[key]

    def pipe(self, key: str) -> Pipe:
        if key not in self.pipes:
            reject("unknown-pipe", f"未知管段 {key}")
        return self.pipes[key]

    def device(self, key: str) -> Device:
        if key not in self.devices:
            reject("unknown-device", f"未知设备 {key}")
        return self.devices[key]

    def routes_for(self, plant: str, district: str, include_retired: bool = False):
        result = []
        for key in sorted(self.routes):
            route = self.routes[key]
            if key[:2] != (plant, district):
                continue
            if not include_retired and any(p in self.decommissioned for p in route.pipes):
                continue
            result.append(route)
        return tuple(result)

    def routes_for_district(self, district: str, include_retired: bool = False,
                            tokens: bool = True):
        """区域内可用路径；路径编号本身就是 tokens，同一字段也接受热源名。"""
        result = []
        for key in sorted(self.routes):
            route = self.routes[key]
            if route.district != district:
                continue
            if not include_retired and any(p in self.decommissioned for p in route.pipes):
                continue
            result.append(route)
        return tuple(result)

    def route(self, plant: str, district: str, route_id: str | None = None,
              allow_retired: bool = False) -> Route:
        """解析唯一路径。同一热源存在多条路径时必须显式给出路径编号。"""
        candidates = self.routes_for(plant, district, include_retired=True)
        if not candidates:
            reject("unknown-route", f"{plant} 无法服务 {district}")
        if route_id is not None:
            for route in candidates:
                if route.id == route_id:
                    if not allow_retired and any(p in self.decommissioned for p in route.pipes):
                        reject("route-retired", f"路径 {route_id} 使用已停用管段")
                    return route
            reject("unknown-route", f"{plant}/{district} 没有路径 {route_id}")
        active = [route for route in candidates if not any(p in self.decommissioned for p in route.pipes)]
        if not active:
            if not allow_retired:
                reject("route-retired", f"{plant}/{district} 没有在役路径")
            active = list(candidates)
        if len(active) > 1:
            reject("route-ambiguous",
                   f"{plant}/{district} 有多条同源路径，需指明 {sorted(r.id for r in active)}")
        return active[0]

    def parse_position(self, token: str, district: str):
        """校验现场阀位标识可能指向的路径；只做格式与存在性检查，不做唯一性判定。"""
        self.district(district)
        if any(route.id == token for route in self.routes.values() if route.district == district):
            return token
        if any(route.plant == token for route in self.routes_for_district(district, include_retired=True)):
            return token
        reject("unknown-position", f"{token} 不是 {district} 的热源或路径")

    def route_by_id(self, route_id: str) -> Route:
        for route in self.routes.values():
            if route.id == route_id:
                return route
        reject("unknown-route", f"没有路径 {route_id}")

    def resolve_route(self, token: str, district: str) -> Route:
        """把现场回报的热源或路径标识解析成唯一路径。

        设备只回报热源而该热源在本区有多条路径时，无法证明实际走的是哪一段。
        """
        zone = self.district(district)
        for route in self.routes_for_district(zone.id, include_retired=True):
            if route.id == token:
                return route
        active = self.routes_for_district(zone.id)
        matching = [route for route in active if route.plant == token]
        if not matching:
            reject("unknown-position", f"{token} 不是 {district} 的在役热源或路径")
        if len(matching) > 1:
            reject("route-ambiguous",
                   f"{token} 在 {district} 有多条路径，无法确认实际管段 {sorted(r.id for r in matching)}")
        return matching[0]

    def candidate_routes(self, district: str):
        self.district(district)
        return tuple(sorted(self.routes_for_district(district), key=lambda route: (route.plant, route.id)))

    def add_pipe(self, raw) -> Pipe:
        pipe = self.parse_pipe(raw)
        if pipe.id in self.pipes:
            reject("pipe-exists", f"管段已存在 {pipe.id}")
        if pipe.id in self.decommissioned:
            reject("pipe-exists", f"管段名已停用 {pipe.id}")
        self.pipes[pipe.id] = pipe
        return pipe

    def add_route(self, raw) -> Route:
        route = self.parse_route(raw)
        key = (route.plant, route.district, route.id)
        if key in self.routes:
            reject("route-exists", f"路径已存在 {route.id}")
        if any(set(existing.pipes) == set(route.pipes)
               for existing in self.routes_for(route.plant, route.district, include_retired=True)):
            reject("route-exists", "同一热源到同一区域已有相同管段组成的路径")
        self._check_route(route)
        self.routes[key] = route
        return route

    def retire_pipe(self, key: str) -> Pipe:
        pipe = self.pipe(key)
        if key in self.decommissioned:
            reject("pipe-retired", f"管段已停用 {key}")
        blocked = []
        for district in sorted(self.districts):
            remaining = [r for r in self.routes_for_district(district)
                         if key not in r.pipes]
            if not remaining:
                blocked.append(f"换热区 {district}")
        for plant in sorted(self.plants):
            remaining = [r for r in self.routes.items()
                         if r[1].plant == plant and key not in r[1].pipes]
            if not remaining:
                blocked.append(f"热源 {plant}")
        if blocked:
            reject("pipe-required", "停用后无替代路径：" + "、".join(blocked))
        self.decommissioned.add(key)
        return pipe

    def route_token(self, route: Route) -> str:
        """外部可见的路径标识：同源唯一时沿用热源名，多路径时必须用路径编号。"""
        siblings = self.routes_for(route.plant, route.district, include_retired=True)
        return route.id if len(siblings) > 1 else route.plant

    def route_view_pipe(self, pipe: Pipe) -> dict:
        return {"pipe": pipe.id, "capacity": pipe.capacity}

    def configuration(self) -> dict:
        """把当前运行时配置还原为可重新安装的站点文档。"""
        return {
            "site": self.id,
            "clock": {"step": self.step, "freshness": self.freshness,
                      "command_ttl": self.command_ttl, "lateness": self.lateness},
            "plants": [{"id": p.id, "probe": p.probe, "capacity": p.capacity,
                        "temperature": p.temperature.pair(), "freshness": p.freshness}
                       for p in sorted(self.plants.values(), key=lambda p: p.id)],
            "districts": [{
                "id": d.id, "selector": d.selector, "supply_meter": d.supply_meter,
                "receipt_meter": d.receipt_meter, "minimum_temperature": d.minimum_temperature,
                "measurement_error": d.measurement_error, "maximum_loss": d.maximum_loss,
                "max_gap": d.max_gap, "critical_minimum": d.critical_minimum,
                "maximum_outage": d.maximum_outage,
            } for d in sorted(self.districts.values(), key=lambda d: d.id)],
            "pipes": [{"id": p.id, "capacity": p.capacity,
                       "retired": p.id in self.decommissioned}
                      for p in sorted(self.pipes.values(), key=lambda p: p.id)],
            "routes": [{"id": r.id, "plant": r.plant, "district": r.district,
                        "pipes": list(r.pipes), "loss": r.loss, "capacity": r.capacity}
                       for r in sorted(self.routes.values(), key=lambda r: r.id)],
            "devices": [{"id": d.id, "generation": d.generation, "role": d.role,
                         "owner": d.owner}
                        for d in sorted(self.devices.values(), key=lambda d: d.id)],
        }

    def route_view(self, route: Route) -> dict:
        return {"id": route.id, "plant": route.plant, "district": route.district,
                "pipes": list(route.pipes), "loss": route.loss, "capacity": route.capacity}
