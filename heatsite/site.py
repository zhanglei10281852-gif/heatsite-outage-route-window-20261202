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


@dataclass(frozen=True, slots=True)
class Pipe:
    id: str
    capacity: int


@dataclass(frozen=True, slots=True)
class Route:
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
        self.devices = self._indexed(data["devices"], self._device, "设备")
        self.routes = {}
        for raw_route in array(data["routes"], "供热路径"):
            route = self._route(raw_route)
            key = (route.plant, route.district)
            if key in self.routes:
                reject("route", f"重复路径 {key}")
            self.routes[key] = route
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
        ))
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
        )

    @staticmethod
    def _pipe(raw):
        data = mapping(raw, "管段", ("id", "capacity"))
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

    @staticmethod
    def _route(raw):
        data = mapping(raw, "路径", ("plant", "district", "pipes", "loss", "capacity"))
        pipes = tuple(identifier(i, "管段") for i in array(data["pipes"], "路径管段", 24))
        if not pipes or len(set(pipes)) != len(pipes):
            reject("route", "路径需包含不同的管段")
        return Route(
            identifier(data["plant"], "热源"),
            identifier(data["district"], "换热区"),
            pipes,
            integer(data["loss"], "温降", 0, 2500),
            integer(data["capacity"], "路径容量", 1),
        )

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

    def _verify_routes(self):
        served = set()
        used = set()
        for route in self.routes.values():
            plant = self.plant(route.plant)
            zone = self.district(route.district)
            if any(name not in self.pipes for name in route.pipes):
                reject("route", f"{plant.id}/{zone.id} 有未知管段")
            if min(plant.capacity, route.capacity, *(self.pipes[p].capacity for p in route.pipes)) < zone.critical_minimum:
                reject("route", f"{plant.id}/{zone.id} 路径不足以保障区域最低预约")
            if plant.temperature.high - route.loss < zone.minimum_temperature:
                reject("route", f"{plant.id}/{zone.id} 即使满温也无法支持")
            served.add(zone.id)
            used.add(plant.id)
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

    def device(self, key: str) -> Device:
        if key not in self.devices:
            reject("unknown-device", f"未知设备 {key}")
        return self.devices[key]

    def route(self, plant: str, district: str) -> Route:
        key = (plant, district)
        if key not in self.routes:
            reject("unknown-route", f"{plant} 无法服务 {district}")
        return self.routes[key]

    def candidates(self, district: str):
        self.district(district)
        return tuple(self.routes[key] for key in sorted(self.routes) if key[1] == district)

