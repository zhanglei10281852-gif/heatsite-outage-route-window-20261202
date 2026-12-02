from __future__ import annotations

from .model import Band, Evidence, canonical, choice, identifier, integer, mapping, reject


class Telemetry:
    def __init__(self, site, store):
        self.site = site
        self.store = store
        self.db = store.db

    def start(self, data, now, ref):
        item = mapping(data, "设备启动", ("device", "generation", "boot", "captured"))
        device = self.site.device(identifier(item["device"], "设备"))
        generation = integer(item["generation"], "装位代次", 1)
        boot = integer(item["boot"], "启动代次", 1)
        captured = integer(item["captured"], "启动时间", 0, now)
        if generation != device.generation:
            reject("generation", "启动报告不属于当前装位")
        previous = self.boot(device.id, now)
        if previous and (boot <= previous["boot"] or captured <= previous["start"]):
            reject("boot-order", "启动代次与实时时刻都应向前")
        last = self.store.one(
            "SELECT MAX(captured) AS last FROM packets WHERE device=? AND generation=?",
            (device.id, generation),
        )["last"]
        if last is not None and captured <= last:
            reject("boot-overlap", "新启动时间与已采信上一代报告相冲突")
        self.db.execute("INSERT INTO boots VALUES(?,?,?,?,?)", (device.id, generation, boot, captured, ref))
        self.store.log(now, "boot", device.id, {"boot": boot, "captured": captured, "ref": ref})
        return {"device": device.id, "boot": boot, "captured": captured, "role": device.role}

    def boot(self, device_id, tick):
        generation = self.site.device(device_id).generation
        return self.store.one(
            """SELECT * FROM boots WHERE device=? AND generation=? AND start<=?
               ORDER BY start DESC LIMIT 1""",
            (device_id, generation, tick),
        )

    def receive(self, ref, raw, now):
        data = mapping(raw, "报文", ("device", "generation", "boot", "seq", "captured", "kind", "values"))
        device = self.site.device(identifier(data["device"], "设备"))
        generation = integer(data["generation"], "装位代次", 1)
        captured = integer(data["captured"], "采集时间", 0, now)
        boot_number = integer(data["boot"], "启动代次", 1)
        seq = integer(data["seq"], "设备序列", 1)
        kind = choice(data["kind"], "报文类型", ("observation", "link"))
        if device.generation != generation:
            reject("generation", "报文不属于当前装位")
        boot = self.boot(device.id, captured)
        if boot is None or boot["boot"] != boot_number:
            reject("boot", "采集时间不属于申报的设备启动代次")
        values = self._values(device, kind, data["values"])
        row = {
            "id": ref,
            "device": device.id,
            "generation": generation,
            "boot": boot_number,
            "seq": seq,
            "captured": captured,
            "arrived": now,
            "kind": kind,
            "data": values,
        }
        args = (device.id, generation, boot_number)
        existing = self.store.one(
            "SELECT * FROM packets WHERE device=? AND generation=? AND boot=? AND seq=?",
            args + (seq,),
        )
        if existing:
            old = self.store.decoded("packets", existing)
            for key in ("captured", "kind", "data"):
                if old[key] != row[key]:
                    reject("packet-conflict", "同代次序列已登记不同数据")
            return old, False
        self._sequence(args, seq, captured)
        self._counter(args, row)
        self.db.execute(
            """INSERT INTO packets(id,device,generation,boot,seq,captured,arrived,kind,data)
               VALUES(?,?,?,?,?,?,?,?,?)""",
            (ref, *args, seq, captured, now, kind, canonical(values)),
        )
        self.store.log(now, "packet", device.id, {"ref": ref, "boot": boot_number, "seq": seq, "captured": captured})
        return row, True

    def _sequence(self, args, seq, captured):
        conflict = self.store.one(
            """SELECT id FROM packets WHERE device=? AND generation=? AND boot=? AND
               ((seq < ? AND captured>=?) OR (seq > ? AND captured<=?)) LIMIT 1""",
            args + (seq, captured, seq, captured),
        )
        if conflict:
            reject("sequence-order", "设备序列与采集时间冲突")

    def _counter(self, args, row):
        if self.site.device(row["device"]).role not in {"supply_meter", "receipt_meter"}:
            return
        if row["kind"] != "observation":
            return
        value = row["data"]["counter"]
        for op, order in (("<", "DESC"), (">", "ASC")):
            neighbor = self.store.one(
                f"""SELECT data FROM packets WHERE device=? AND generation=? AND boot=?
                   AND kind='observation' AND seq{op}? ORDER BY seq {order} LIMIT 1""",
                args + (row["seq"],),
            )
            if neighbor:
                prev = self.store.decoded("packets", neighbor)["data"]["counter"]
                if (op == "<" and prev > value) or (op == ">" and prev < value):
                    reject("counter-order", "同一启动代次的累计表不得回退")

    def _values(self, device, kind, raw):
        if kind == "link":
            values = mapping(raw, "链路", ("state",))
            return {"state": choice(values["state"], "链路状态", ("up", "down"))}
        if device.role == "plant":
            return self._plant_values(device, raw)
        if device.role == "selector":
            return self._selector_values(device, raw)
        return {"counter": integer(mapping(raw, "热量计", ("counter",))["counter"], "累计读数")}

    def _plant_values(self, device, raw):
        data = mapping(raw, "热源工况", ("temperature", "capacity", "state"))
        plant = self.site.plant(device.owner)
        temperature = Band.read(data["temperature"], "温度区间", -500, 2000)
        if not plant.temperature.intersection(temperature) == temperature:
            reject("probe-range", "热源温度报告超出登记量程")
        capacity = Band.read(data["capacity"], "出力区间", 0, plant.capacity)
        return {
            "temperature": temperature.pair(),
            "capacity": capacity.pair(),
            "state": choice(data["state"], "出力状态", ("running", "stopped")),
        }

    def _selector_values(self, device, raw):
        data = mapping(raw, "实际阀位", ("position", "settled"), ("command", "result"))
        position = data["position"]
        if position is not None:
            self.site.parse_position(identifier(position, "热源或路径"), device.owner)
        if type(data["settled"]) is not bool:
            reject("format", "settled 须为布尔值")
        if ("command" in data) != ("result" in data):
            reject("format", "命令回报需要同时给出命令号和结果")
        result = {"position": position, "settled": data["settled"]}
        if "command" in data:
            result["command"] = identifier(data["command"], "命令号")
            result["result"] = choice(data["result"], "命令结果", ("accepted", "executed", "rejected"))
        return result

    def current(self, device_id, tick, freshness):
        boot = self.boot(device_id, tick)
        if boot is None:
            return None, Evidence(False, "unstarted", detail=f"{device_id} 没有启动证据")
        args = (device_id, boot["generation"], boot["boot"], tick)
        base = """SELECT * FROM packets WHERE device=? AND generation=? AND boot=? AND captured<=?"""
        status = self.store.decoded("packets", self.store.one(base + " AND kind='link' ORDER BY captured DESC LIMIT 1", args))
        if status and status["data"]["state"] == "down":
            return None, Evidence(False, "offline", (status["id"],), f"{device_id} 已断连")
        reading = self.store.decoded("packets", self.store.one(
            base + """ AND kind='observation' AND COALESCE(json_extract(data,'$.result'),'')!='accepted'
                       ORDER BY captured DESC LIMIT 1""", args,
        ))
        if reading is None or tick - reading["captured"] >= freshness:
            return None, Evidence(False, "stale", (boot["ref"],), f"{device_id} 缺少当前工况")
        if status is not None and reading["captured"] < status["captured"]:
            return None, Evidence(False, "reconnect-unproved", (status["id"],), "重连后尚未收到工况")
        return reading, Evidence(True, "observed", (reading["id"],))

    def plant_facts(self, plant, now):
        reading, evidence = self.current(plant.probe, now, plant.freshness)
        if reading is None:
            return None, evidence
        if reading["data"]["state"] != "running":
            return None, Evidence(False, "plant-stopped", evidence.refs, f"{plant.id} 未出力")
        return reading["data"], evidence

    def selector(self, district, now):
        return self.current(district.selector, now, self.site.freshness)

    def packet(self, ref):
        result = self.store.decoded("packets", self.store.one("SELECT * FROM packets WHERE id=?", (ref,)))
        if result is None:
            reject("unknown-packet", f"没有报文 {ref}")
        return result

    def samples(self, device_id, start, end):
        device = self.site.device(device_id)
        rows = self.store.all(
            """SELECT * FROM packets WHERE device=? AND generation=?
               AND captured BETWEEN ? AND ?
               ORDER BY captured,seq""",
            (device.id, device.generation, start, end),
        )
        return [self.store.decoded("packets", row) for row in rows]

    def inspect(self, device_id, now):
        dev = self.site.device(device_id)
        reading, evidence = self.current(dev.id, now, self.site.freshness)
        return {
            "device": dev.id,
            "role": dev.role,
            "current_boot": self.boot(dev.id, now),
            "observation": reading,
            "evidence": evidence.as_dict(),
        }

