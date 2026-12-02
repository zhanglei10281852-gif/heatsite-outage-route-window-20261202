from __future__ import annotations

from .model import Evidence, canonical, identifier, mapping, reject


ACTIVE = ("closing", "opening", "blocked")


class Control:
    def __init__(self, site, store, telemetry, commitments):
        self.site = site
        self.store = store
        self.db = store.db
        self.telemetry = telemetry
        self.commitments = commitments

    def get(self, key):
        row = self.store.decoded("transfers", self.store.one("SELECT * FROM transfers WHERE id=?", (key,)))
        if row is None:
            reject("unknown-transfer", f"没有换源任务 {key}")
        row["commands"] = self.store.all("SELECT * FROM commands WHERE transfer=? ORDER BY attempt", (key,))
        return row

    def active(self, district):
        row = self.store.one(
            "SELECT id FROM transfers WHERE district=? AND state IN ('closing','opening','blocked')",
            (district,),
        )
        return self.get(row["id"]) if row else None

    def open_route(self, district):
        return self.store.one("SELECT * FROM route_intervals WHERE district=? AND end IS NULL", (district,))

    def intervals(self, district):
        self.site.district(district)
        return self.store.all("SELECT * FROM route_intervals WHERE district=? ORDER BY start, CASE WHEN end IS NULL THEN 1 ELSE 0 END, booking", (district,))

    def begin(self, raw, now):
        data = mapping(raw, "换源申请", ("transfer", "booking"))
        ref = identifier(data["transfer"], "换源号")
        if self.store.one("SELECT id FROM transfers WHERE id=?", (ref,)):
            reject("transfer-exists", "换源编号已存在")
        booking = self.commitments.get(identifier(data["booking"], "预约"))
        district = self.site.district(booking["district"])
        busy = self.active(district.id)
        if busy:
            reject("transfer-busy", f"{district.id} 已有未结换源 {busy['id']}")
        observation, evidence = self.telemetry.selector(district, now)
        evidence.require()
        if not observation["data"]["settled"]:
            reject("unsettled", "当前阀位未稳定")
        self.commitments.operable(booking, now).require()
        old = observation["data"]["position"]
        target = booking["plant"]
        route = self.open_route(district.id)
        if route and route["plant"] != old:
            reject("reconcile-first", "台账与实际阀位不同，请先核对")
        self.db.execute(
            """INSERT INTO transfers(id,booking,district,start,previous,target,state)
               VALUES(?,?,?,?,?,?,'opening')""",
            (ref, booking["id"], district.id, now, old, target),
        )
        self.store.log(now, "transfer-started", ref, {"previous": old, "target": target, "observed": observation["id"]})
        if old == target:
            self._finish(ref, booking, observation, now)
        elif old is None:
            self._issue(ref, district, target, now)
        else:
            self._state(ref, "closing", "")
            self._issue(ref, district, None, now)
        return self.get(ref)

    def _state(self, ref, state, reason):
        self.db.execute("UPDATE transfers SET state=?, reason=? WHERE id=?", (state, reason, ref))

    def _proof(self, ref, observation):
        row = self.get(ref)
        proofs = row["proof"]
        proofs.append(observation["id"])
        self.db.execute("UPDATE transfers SET proof=? WHERE id=?", (canonical(proofs), ref))

    def _issue(self, transfer, district, target, now):
        boot = self.telemetry.boot(district.selector, now)
        last = self.store.one("SELECT MAX(attempt) AS n FROM commands WHERE transfer=?", (transfer,))["n"]
        attempt = (last or 0) + 1
        # 指令编号独立于用户提供的换源号并受数据库唯一约束。
        sequence = self.store.one("SELECT COALESCE(MAX(rowid),0)+1 AS n FROM commands")["n"]
        key = f"cmd-{sequence}"
        self.db.execute(
            """INSERT INTO commands(id,transfer,device,boot,generation,target,state,issued,deadline,attempt)
               VALUES(?,?,?,?,?,?,'pending',?,?,?)""",
            (key, transfer, district.selector, boot["boot"], boot["generation"], target, now,
             now + self.site.command_ttl, attempt),
        )
        self.store.log(now, "command", transfer, {"command": key, "target": target, "boot": boot["boot"]})
        return key

    def _close_interval(self, district, moment, ref):
        opened = self.open_route(district)
        if opened is None:
            return
        if moment < opened["start"]:
            reject("old-position", "更早的阀位不能覆盖当前供热区间")
        self.db.execute(
            """UPDATE route_intervals SET end=?,closed_by=? WHERE district=? AND end IS NULL""",
            (moment, ref, district),
        )

    def _finish(self, ref, booking, observation, now):
        moment = max(booking["start"], observation["captured"], self.get(ref)["start"])
        previous = self.open_route(booking["district"])
        if previous and previous["booking"] == booking["id"]:
            self._state(ref, "complete", "")
        else:
            self._close_interval(booking["district"], moment, observation["id"])
            same_start = self.store.one(
                "SELECT * FROM route_intervals WHERE district=? AND start=? AND booking=?",
                (booking["district"], moment, booking["id"]),
            )
            if same_start:
                reject("position-overlap", "同刻同预约已办理过物理供热，须等待更新的观察")
            self.db.execute(
                """INSERT INTO route_intervals(district,plant,start,booking,opened_by)
                   VALUES(?,?,?,?,?)""",
                (booking["district"], booking["plant"], moment, booking["id"], observation["id"]),
            )
            self._state(ref, "complete", "")
        self._proof(ref, observation)
        self.db.execute("UPDATE transfers SET completed=? WHERE id=?", (now, ref))
        self.store.log(now, "transfer-complete", ref, {"booking": booking["id"], "proof": observation["id"]})

    def _block(self, transfer, now, code, command=None, ref=None):
        self._state(transfer, "blocked", code)
        self.store.log(now, "transfer-blocked", transfer, {"reason": code, "command": command, "proof": ref})

    def expire(self, now):
        rows = self.store.all(
            "SELECT * FROM commands WHERE state='pending' AND deadline<=? ORDER BY deadline,id", (now,),
        )
        for command in rows:
            self.db.execute("UPDATE commands SET state='unknown' WHERE id=?", (command["id"],))
            self._block(command["transfer"], now, "command-timeout", command["id"])
        return [row["id"] for row in rows]

    def reboot(self, device, boot, now):
        rows = self.store.all(
            "SELECT * FROM commands WHERE device=? AND boot<>? AND state='pending' ORDER BY id",
            (device, boot),
        )
        for command in rows:
            self.db.execute("UPDATE commands SET state='unknown' WHERE id=?", (command["id"],))
            self._block(command["transfer"], now, "device-restarted", command["id"])
        return [row["id"] for row in rows]

    def observation(self, observation, now):
        device = self.site.device(observation["device"])
        if device.role != "selector" or observation["kind"] != "observation":
            return None
        data = observation["data"]
        if "command" not in data:
            self._observe_divergence(device.owner, observation, now)
            return None
        command = self.store.one("SELECT * FROM commands WHERE id=?", (data["command"],))
        if command is None:
            reject("unknown-command", "回报所引用的命令不存在")
        if (
            observation["device"] != command["device"]
            or observation["boot"] != command["boot"]
            or observation["generation"] != command["generation"]
            or not command["issued"] <= observation["captured"] < command["deadline"]
        ):
            reject("command-context", "回报与指令的设备、代次或时间不符")
        transfer = self.get(command["transfer"])
        if command["state"] != "pending":
            self._observe_divergence(transfer["district"], observation, now)
            return transfer
        if data["result"] == "accepted":
            self.store.log(now, "command-accepted", transfer["id"], {"proof": observation["id"]})
            return transfer
        if data["result"] == "rejected":
            self._observe_divergence(transfer["district"], observation, now)
            self.db.execute("UPDATE commands SET state='rejected',observed_by=? WHERE id=?",
                            (observation["id"], command["id"]))
            self._block(transfer["id"], now, "device-rejected", command["id"], observation["id"])
            return self.get(transfer["id"])
        return self._executed(command, transfer, observation, now)

    def _executed(self, command, transfer, observation, now):
        values = observation["data"]
        if values["position"] != command["target"] or not values["settled"]:
            self._observe_divergence(transfer["district"], observation, now)
            self.db.execute("UPDATE commands SET state='unknown',observed_by=? WHERE id=?",
                            (observation["id"], command["id"]))
            self._block(transfer["id"], now, "unproved-position", command["id"], observation["id"])
            return self.get(transfer["id"])
        zone = self.site.district(transfer["district"])
        current, evidence = self.telemetry.selector(zone, now)
        if current is None or current["id"] != observation["id"]:
            self.db.execute("UPDATE commands SET state='unknown',observed_by=? WHERE id=?",
                            (observation["id"], command["id"]))
            self._block(transfer["id"], now, "superseded-position", command["id"], observation["id"])
            return self.get(transfer["id"])
        self.db.execute("UPDATE commands SET state='proved',observed_by=? WHERE id=?",
                        (observation["id"], command["id"]))
        booking = self.commitments.get(transfer["booking"])
        if transfer["state"] == "closing":
            self._close_interval(zone.id, observation["captured"], observation["id"])
            self._proof(transfer["id"], observation)
            if transfer["target"] is None:
                return self._stopped(transfer, observation, now)
            check = self.commitments.operable(booking, now)
            if check.ok:
                self._state(transfer["id"], "opening", "")
                self._issue(transfer["id"], zone, transfer["target"], now)
            else:
                self._block(transfer["id"], now, check.code, command["id"], observation["id"])
        elif self.commitments.operable(booking, now).ok:
            self._finish(transfer["id"], booking, observation, now)
        else:
            self._proof(transfer["id"], observation)
            self._block(transfer["id"], now, "unsupported-open", command["id"], observation["id"])
        return self.get(transfer["id"])

    def _observe_divergence(self, district, observation, now):
        old = self.open_route(district)
        values = observation["data"]
        if not values["settled"] or values.get("result") == "accepted":
            return
        current, _ = self.telemetry.selector(self.site.district(district), now)
        if current is None or current["id"] != observation["id"]:
            return
        if old and values["position"] != old["plant"] and observation["captured"] >= old["start"]:
            self._close_interval(district, observation["captured"], observation["id"])
            self.store.log(now, "unexpected-position", district, {"proof": observation["id"], "old": old["plant"],
                                                                 "observed": values["position"]})

    def recover(self, raw, now):
        data = mapping(raw, "现场核对", ("transfer", "observation", "action"))
        transfer = self.get(identifier(data["transfer"], "换源号"))
        if transfer["state"] != "blocked":
            reject("not-blocked", "只有待核对换源可执行此操作")
        district = self.site.district(transfer["district"])
        current, proof = self.telemetry.selector(district, now)
        proof.require()
        chosen = identifier(data["observation"], "当前阀位凭据")
        if current["id"] != chosen or current["captured"] < transfer["start"] or not current["data"]["settled"]:
            reject("reconciliation-proof", "需要本次换源后的最新实稳回证")
        action = data["action"]
        position = current["data"]["position"]
        if transfer["target"] is None:
            return self._recover_stop(transfer, district, current, action, now)
        if action == "abandon":
            if position not in {None, transfer["previous"]}:
                reject("unsafe-abandon", "请先确认已关闭或回到原阀位")
            if position is None:
                self._close_interval(district.id, current["captured"], chosen)
            self._proof(transfer["id"], current)
            self._state(transfer["id"], "abandoned", "")
            self.store.log(now, "transfer-abandoned", transfer["id"], {"proof": chosen})
        elif action == "continue":
            booking = self.commitments.get(transfer["booking"])
            self.commitments.operable(booking, now).require()
            if position == transfer["target"]:
                self._finish(transfer["id"], booking, current, now)
            elif position is None:
                self._close_interval(district.id, current["captured"], chosen)
                self._proof(transfer["id"], current)
                self._state(transfer["id"], "opening", "")
                self._issue(transfer["id"], district, transfer["target"], now)
            elif position == transfer["previous"]:
                self._proof(transfer["id"], current)
                self._state(transfer["id"], "closing", "")
                self._issue(transfer["id"], district, None, now)
            else:
                reject("unexpected-source", "当前为未经本次换源确认的第三热源")
        else:
            reject("format", "核对操作须为 abandon 或 continue")
        return self.get(transfer["id"])

    def isolate(self, raw, now):
        data = mapping(raw, "停供隔离", ("transfer", "district"))
        key = identifier(data["transfer"], "停供号")
        district = self.site.district(identifier(data["district"], "换热区"))
        if self.store.one("SELECT id FROM transfers WHERE id=?", (key,)):
            reject("transfer-exists", "停供编号已存在")
        prior = self.active(district.id)
        if prior:
            reject("transfer-busy", "换源正在办理，停供需先处置该任务")
        current, proof = self.telemetry.selector(district, now)
        proof.require()
        if not current["data"]["settled"]:
            reject("unsettled", "当前阀位未稳定")
        old = self.open_route(district.id)
        if old is None:
            reject("no-route", "没有可办理定向停供的供热区间")
        actual = current["data"]["position"]
        if actual not in (None, old["plant"]):
            reject("reconcile-first", "当前阀位与供热区间不符")
        self.db.execute(
            """INSERT INTO transfers(id,booking,district,start,previous,target,state)
               VALUES(?,?,?,?,?,NULL,'closing')""",
            (key, old["booking"], district.id, now, old["plant"]),
        )
        self.store.log(now, "isolation-started", key, {"district": district.id, "proof": current["id"]})
        if actual is None:
            self._close_interval(district.id, current["captured"], current["id"])
            self._proof(key, current)
            return self._stopped(self.get(key), current, now)
        self._issue(key, district, None, now)
        return self.get(key)

    def _stopped(self, transfer, observation, now):
        key = transfer["id"]
        self._state(key, "complete", "")
        self.db.execute("UPDATE transfers SET completed=? WHERE id=?", (now, key))
        self.store.log(now, "isolation-complete", key,
                       {"district": transfer["district"], "proof": observation["id"]})
        return self.get(key)

    def _recover_stop(self, transfer, district, observation, action, now):
        key = transfer["id"]
        position = observation["data"]["position"]
        if action not in {"abandon","continue"}:
            reject("format", "核对操作须为 abandon 或 continue")
        if position not in {None, transfer["previous"]}:
            reject("unexpected-source", "当前为未经原停供任务确认的热源")
        self._proof(key, observation)
        if position is None:
            self._close_interval(district.id, observation["captured"], observation["id"])
            return self._stopped(transfer, observation, now)
        if action == "abandon":
            self._state(key, "abandoned", "")
            self.store.log(now, "isolation-abandoned", key, {"proof": observation["id"]})
        else:
            self._state(key, "closing", "")
            self._issue(key, district, None, now)
        return self.get(key)

