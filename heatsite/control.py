from __future__ import annotations

from .model import DomainError, Evidence, canonical, identifier, mapping, reject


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
            reject("unknown-transfer", f"没有换路任务 {key}")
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
        return self.store.all(
            """SELECT * FROM route_intervals WHERE district=?
               ORDER BY start, CASE WHEN end IS NULL THEN 1 ELSE 0 END, booking""",
            (district,),
        )

    @staticmethod
    def _position_route(token, district, site):
        """把实际阀位解释为路径；只回报热源且有多条同源路径时返回 None 表示未证实。"""
        if token is None:
            return None
        try:
            return site.resolve_route(token, district)
        except DomainError:
            return None

    def begin(self, raw, now, source=None, maintenance=None):
        data = mapping(raw, "换路申请", ("transfer", "booking"), ("target_route",))
        ref = identifier(data["transfer"], "换路号")
        if self.store.one("SELECT id FROM transfers WHERE id=?", (ref,)):
            reject("transfer-exists", "换路编号已存在")
        booking = self.commitments.get(identifier(data["booking"], "预约"))
        district = self.site.district(booking["district"])
        busy = self.active(district.id)
        if busy:
            reject("transfer-busy", f"{district.id} 已有未结换路 {busy['id']}")
        observation, evidence = self.telemetry.selector(district, now)
        evidence.require()
        if not observation["data"]["settled"]:
            reject("unsettled", "当前阀位未稳定")
        self.commitments.operable(booking, now).require()
        booked = self.commitments.route_of(booking)
        target_route = booked.id
        if "target_route" in data:
            chosen = self.site.route_by_id(identifier(data["target_route"], "目标路径"))
            if chosen.district != district.id:
                reject("route-mismatch", "目标路径不属于该换热区")
            if chosen.id != (booking["route"] or ""):
                reject("booking-route", "换路目标须为预约所绑定的路径")
            target_route = chosen.id
        old_token = observation["data"]["position"]
        old = self._position_route(old_token, district.id, self.site)
        route = self.open_route(district.id)
        if route is not None:
            if old is None:
                # 台账只有热源级、回报也只到热源级：可以沿原热源换路，但管段仍未证实。
                if route["route"] is None and route["plant"] == old_token:
                    self.store.log(now, "route-unproved", district.id,
                                   {"booking": booking["id"], "token": old_token,
                                    "target": target_route})
                else:
                    reject("reconcile-first", "台账有物理路径，但当前阀位无法证实对应的实际管段")
            elif route["route"] and route["route"] != old.id:
                reject("reconcile-first", "台账与实际阀位不同，请先核对")
            elif not route["route"] and route["plant"] != old.plant:
                reject("reconcile-first", "台账与实际阀位不同，请先核对")
        previous_token = old.id if old else old_token
        self.db.execute(
            """INSERT INTO transfers(id,booking,district,start,previous,target,state,source,maintenance)
               VALUES(?,?,?,?,?,?,'opening',?,?)""",
            (ref, booking["id"], district.id, now, previous_token, target_route,
             source, maintenance),
        )
        self.store.log(now, "transfer-started", ref,
                       {"previous": previous_token, "target": target_route,
                        "observed": observation["id"], "route_proved": old is not None})
        if old and old.id == target_route:
            self._finish(ref, booking, observation, now)
        elif old_token is None or route is None:
            # 台账没有在供区间：直接开启即可，无需先发关闭指令。
            self._issue(ref, district, target_route, now)
        else:
            self._state(ref, "closing", "")
            self._issue(ref, district, None, now)
        return self.get(ref)

    def _command_token(self, route_id):
        if route_id is None:
            return None
        return self.site.route_token(self.site.route_by_id(route_id))

    def _token_matches(self, token, route):
        try:
            return self.site.route_by_id(token).id == route.id
        except DomainError:
            return route.plant == token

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
        # 指令编号独立于用户提供的换路号并受数据库唯一约束。
        sequence = self.store.one("SELECT COALESCE(MAX(rowid),0)+1 AS n FROM commands")["n"]
        key = f"cmd-{sequence}"
        self.db.execute(
            """INSERT INTO commands(id,transfer,device,boot,generation,target,state,issued,deadline,attempt)
               VALUES(?,?,?,?,?,?,'pending',?,?,?)""",
            (key, transfer, district.selector, boot["boot"], boot["generation"],
             self._command_token(target), now, now + self.site.command_ttl, attempt),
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
        self.store.log(moment, "route-closed", district, {"proof": ref, "booking": opened["booking"]})

    def _finish(self, ref, booking, observation, now):
        moment = max(booking["start"], observation["captured"], self.get(ref)["start"])
        token = observation["data"]["position"]
        route = self._position_route(token, booking["district"], self.site)
        # 只看到热源名而无法判定支路时，区间不写路径；保留热源，容量按“可能占用”处理。
        route_id = route.id if route else None
        if route:
            plant = route.plant
        elif token in self.site.plants:
            plant = token
        else:
            plant = booking["plant"]
        self._proof(ref, observation)
        previous = self.open_route(booking["district"])
        previous_token = (previous["route"] or previous["plant"]) if previous else None
        if previous and previous["booking"] == booking["id"] and previous["plant"] == plant \
                and (previous_token == route_id or (route_id is None and previous["route"] is None)):
            self._state(ref, "complete", "")
        else:
            self._close_interval(booking["district"], moment, observation["id"])
            same_start = self.store.one(
                "SELECT * FROM route_intervals WHERE district=? AND start=? AND booking=?",
                (booking["district"], moment, booking["id"]),
            )
            if same_start:
                reject("position-overlap", "同刻同预约已办理过物理供热，须等待更新的观察")
            boot = observation["boot"]
            self.db.execute(
                """INSERT INTO route_intervals(district,plant,start,booking,opened_by,
                       route,selector,selector_boot)
                   VALUES(?,?,?,?,?,?,?,?)""",
                (booking["district"], plant, moment, booking["id"], observation["id"],
                 route_id, observation["device"], boot),
            )
            self.store.log(now, "route-opened", booking["district"],
                           {"booking": booking["id"], "route": route_id, "plant": plant,
                            "proof": observation["id"], "selector_boot": boot, "start": moment})
            self._state(ref, "complete", "")
        self.db.execute("UPDATE transfers SET completed=? WHERE id=?", (now, ref))
        self.store.log(now, "transfer-complete", ref,
                       {"booking": booking["id"], "proof": observation["id"], "route": route_id})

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
        zone = self.site.district(transfer["district"])
        position = values["position"]
        proved = values["settled"]
        if command["target"] is None:
            # 关闭只要求稳定停在空位或离开原路径；开启则必须由路径标识证实。
            resolved = self._position_route(position, zone.id, self.site) if position is not None else None
            if not proved or (position is not None and resolved is None):
                return self._unproved(command, transfer, observation, now)
            if position is not None and resolved.id != transfer["previous"]:
                return self._unproved(command, transfer, observation, now)
        else:
            resolved = self._position_route(position, zone.id, self.site)
            matched = resolved is not None and self._token_matches(command["target"], resolved)
            if not proved:
                return self._unproved(command, transfer, observation, now)
            if not matched:
                # 设备只回报热源名而本区同源多路：不能证明走的是目标支路，
                # 但也不可否认为已到位。保留未证实的占用，交由检修评估继续阻塞。
                target = self.site.route_by_id(command["target"])
                if position is None or position != target.plant:
                    return self._unproved(command, transfer, observation, now)
                self.store.log(now, "route-unproven", transfer["district"],
                               {"transfer": transfer["id"], "proof": observation["id"],
                                "target": target.id, "observed": position})
                self.db.execute("UPDATE commands SET state='proved',observed_by=? WHERE id=?",
                                (observation["id"], command["id"]))
                booking = self.commitments.get(transfer["booking"])
                self._finish(transfer["id"], booking, observation, now)
                return self.get(transfer["id"])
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
            if position is not None:
                # 关闭回证指向原热源，但不确定具体支路时，不能据此认定已离开。
                self._block(transfer["id"], now, "route-ambiguous", command["id"], observation["id"])
                return self.get(transfer["id"])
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

    def _unproved(self, command, transfer, observation, now):
        self._observe_divergence(transfer["district"], observation, now)
        self.db.execute("UPDATE commands SET state='unknown',observed_by=? WHERE id=?",
                        (observation["id"], command["id"]))
        self._block(transfer["id"], now, "unproved-position", command["id"], observation["id"])
        return self.get(transfer["id"])

    def _observe_divergence(self, district, observation, now):
        old = self.open_route(district)
        values = observation["data"]
        if not values["settled"] or values.get("result") == "accepted":
            return
        current, _ = self.telemetry.selector(self.site.district(district), now)
        if current is None or current["id"] != observation["id"]:
            return
        position = values["position"]
        resolved = self._position_route(position, district, self.site)
        if old and position is not None and resolved is None:
            # 只看到热源、无法判定支路：保留原区间，不擅自结清。
            self.store.log(now, "position-unconfirmed", district,
                           {"proof": observation["id"], "observed": position, "old": old.get("route")})
            return
        old_route = (old["route"] or old["plant"]) if old else None
        new_route = resolved.id if resolved else None
        if old and new_route != old_route and observation["captured"] >= old["start"]:
            self._close_interval(district, observation["captured"], observation["id"])
            self.store.log(now, "unexpected-position", district, {"proof": observation["id"], "old": old_route,
                                                                 "observed": new_route or position})

    def recover(self, raw, now):
        data = mapping(raw, "现场核对", ("transfer", "observation", "action"))
        transfer = self.get(identifier(data["transfer"], "换路号"))
        if transfer["state"] != "blocked":
            reject("not-blocked", "只有待核对换路可执行此操作")
        district = self.site.district(transfer["district"])
        current, proof = self.telemetry.selector(district, now)
        proof.require()
        chosen = identifier(data["observation"], "当前阀位凭据")
        if current["id"] != chosen or current["captured"] < transfer["start"] or not current["data"]["settled"]:
            reject("reconciliation-proof", "需要本次换路后的最新实稳回证")
        action = data["action"]
        token = current["data"]["position"]
        route = self._position_route(token, district.id, self.site)
        position = route.id if route else token
        if transfer["target"] is None:
            return self._recover_stop(transfer, district, current, action, now)
        if action == "abandon":
            if token is not None and position not in {transfer["previous"]}:
                reject("unsafe-abandon", "请先确认已关闭或回到原路径")
            if token is None:
                self._close_interval(district.id, current["captured"], chosen)
            self._proof(transfer["id"], current)
            self._state(transfer["id"], "abandoned", "")
            self.store.log(now, "transfer-abandoned", transfer["id"], {"proof": chosen})
        elif action == "continue":
            booking = self.commitments.get(transfer["booking"])
            self.commitments.operable(booking, now).require()
            if position == transfer["target"]:
                self._finish(transfer["id"], booking, current, now)
            elif token is None:
                self._close_interval(district.id, current["captured"], chosen)
                self._proof(transfer["id"], current)
                self._state(transfer["id"], "opening", "")
                self._issue(transfer["id"], district, transfer["target"], now)
            elif position == transfer["previous"]:
                self._proof(transfer["id"], current)
                self._state(transfer["id"], "closing", "")
                self._issue(transfer["id"], district, None, now)
            else:
                reject("unexpected-source", "当前为未经本次换路确认的第三条路径")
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
            reject("transfer-busy", "换路正在办理，停供需先处置该任务")
        current, proof = self.telemetry.selector(district, now)
        proof.require()
        if not current["data"]["settled"]:
            reject("unsettled", "当前阀位未稳定")
        old = self.open_route(district.id)
        if old is None:
            reject("no-route", "没有可办理定向停供的供热区间")
        token = current["data"]["position"]
        resolved = self._position_route(token, district.id, self.site)
        if token is not None:
            if resolved is None:
                reject("reconcile-first", "当前阀位无法证实对应的实际管段")
            if old["route"] and resolved.id != old["route"]:
                reject("reconcile-first", "当前阀位与供热区间不符")
            if not old["route"] and resolved.plant != old["plant"]:
                reject("reconcile-first", "当前阀位与供热区间不符")
        self.db.execute(
            """INSERT INTO transfers(id,booking,district,start,previous,target,state,source)
               VALUES(?,?,?,?,?,NULL,'closing','operator')""",
            (key, old["booking"], district.id, now, old["route"] or old["plant"]),
        )
        self.store.log(now, "isolation-started", key, {"district": district.id, "proof": current["id"]})
        if token is None:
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
        token = observation["data"]["position"]
        route = self._position_route(token, district.id, self.site)
        position = route.id if route else token
        if action not in {"abandon", "continue"}:
            reject("format", "核对操作须为 abandon 或 continue")
        if token is not None and position != transfer["previous"]:
            reject("unexpected-source", "当前为未经原停供任务确认的路径")
        self._proof(key, observation)
        if token is None:
            self._close_interval(district.id, observation["captured"], observation["id"])
            return self._stopped(transfer, observation, now)
        if action == "abandon":
            self._state(key, "abandoned", "")
            self.store.log(now, "isolation-abandoned", key, {"proof": observation["id"]})
        else:
            self._state(key, "closing", "")
            self._issue(key, district, None, now)
        return self.get(key)
