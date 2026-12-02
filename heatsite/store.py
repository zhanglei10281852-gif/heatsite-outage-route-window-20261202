from __future__ import annotations

from contextlib import contextmanager
import json
from pathlib import Path
import sqlite3

from .model import canonical, reject

SCHEMA = """
    CREATE TABLE station(
        singleton INTEGER PRIMARY KEY CHECK (singleton=1),
        site TEXT NOT NULL,
        configuration TEXT NOT NULL,
        tick INTEGER NOT NULL CHECK (tick>=0)
    );
    CREATE TABLE operations(
        id TEXT PRIMARY KEY,
        tick INTEGER NOT NULL,
        payload TEXT NOT NULL,
        result TEXT NOT NULL
    );
    CREATE TABLE boots(
        device TEXT NOT NULL,
        generation INTEGER NOT NULL,
        boot INTEGER NOT NULL,
        start INTEGER NOT NULL,
        ref TEXT NOT NULL,
        PRIMARY KEY(device,generation,boot),
        UNIQUE(device,generation,start)
    );
    CREATE TABLE packets(
        id TEXT PRIMARY KEY,
        device TEXT NOT NULL,
        generation INTEGER NOT NULL,
        boot INTEGER NOT NULL,
        seq INTEGER NOT NULL,
        captured INTEGER NOT NULL,
        arrived INTEGER NOT NULL,
        kind TEXT NOT NULL,
        data TEXT NOT NULL,
        UNIQUE(device,generation,boot,seq),
        UNIQUE(device,generation,boot,captured),
        FOREIGN KEY(device,generation,boot) REFERENCES boots(device,generation,boot)
    );
    CREATE INDEX packet_time ON packets(device,captured);
    CREATE TABLE commitments(
        id TEXT PRIMARY KEY,
        district TEXT NOT NULL,
        plant TEXT NOT NULL,
        start INTEGER NOT NULL,
        end INTEGER NOT NULL CHECK(end>start),
        requested INTEGER NOT NULL CHECK(requested>0),
        amount INTEGER NOT NULL CHECK(amount>0),
        temperature INTEGER NOT NULL,
        route TEXT,
        origin_route TEXT,
        origin_amount INTEGER,
        origin_end INTEGER,
        state TEXT NOT NULL CHECK(state IN ('reserved','cancelled')),
        created INTEGER NOT NULL,
        changed INTEGER NOT NULL,
        evidence TEXT NOT NULL
    );
    CREATE INDEX active_capacity ON commitments(plant,start,end) WHERE state='reserved';
    CREATE TABLE transfers(
        id TEXT PRIMARY KEY,
        booking TEXT NOT NULL REFERENCES commitments(id),
        district TEXT NOT NULL,
        start INTEGER NOT NULL,
        completed INTEGER,
        previous TEXT,
        target TEXT,
        state TEXT NOT NULL CHECK(state IN ('closing','opening','complete','blocked','abandoned')),
        reason TEXT NOT NULL DEFAULT '',
        proof TEXT NOT NULL DEFAULT '[]',
        source TEXT,
        maintenance TEXT
    );
    CREATE UNIQUE INDEX one_transfer_per_district
        ON transfers(district) WHERE state IN ('closing','opening','blocked');
    CREATE TABLE commands(
        id TEXT PRIMARY KEY,
        transfer TEXT NOT NULL REFERENCES transfers(id),
        device TEXT NOT NULL,
        boot INTEGER NOT NULL,
        generation INTEGER NOT NULL,
        target TEXT,
        state TEXT NOT NULL CHECK(state IN ('pending','proved','rejected','unknown')),
        issued INTEGER NOT NULL,
        deadline INTEGER NOT NULL,
        observed_by TEXT,
        attempt INTEGER NOT NULL,
        UNIQUE(transfer,attempt)
    );
    CREATE TABLE route_intervals(
        district TEXT NOT NULL,
        plant TEXT NOT NULL,
        start INTEGER NOT NULL,
        end INTEGER CHECK(end>=start),
        booking TEXT NOT NULL REFERENCES commitments(id),
        opened_by TEXT NOT NULL,
        closed_by TEXT,
        route TEXT,
        selector TEXT,
        selector_boot INTEGER,
        PRIMARY KEY(district,start,booking)
    );
    CREATE UNIQUE INDEX one_open_interval ON route_intervals(district) WHERE end IS NULL;
    CREATE TABLE maintenances(
        id TEXT PRIMARY KEY,
        pipe TEXT NOT NULL,
        start INTEGER NOT NULL,
        end INTEGER NOT NULL CHECK(end>start),
        state TEXT NOT NULL CHECK(state IN ('planned','ready','authorized','active','work-complete','restored','deferred','cancelled')),
        created INTEGER NOT NULL,
        changed INTEGER NOT NULL,
        reason TEXT NOT NULL DEFAULT '',
        plan TEXT NOT NULL,
        evidence TEXT NOT NULL,
        resume_phase TEXT NOT NULL DEFAULT '',
        resume_plan TEXT NOT NULL DEFAULT '[]'
    );
    CREATE INDEX maintenance_pipe ON maintenances(pipe,start,end);
    CREATE TABLE maintenance_links(
        maintenance TEXT NOT NULL REFERENCES maintenances(id),
        district TEXT NOT NULL,
        booking TEXT,
        previous_route TEXT,
        replacement_booking TEXT,
        target_route TEXT,
        PRIMARY KEY(maintenance,district)
    );
    CREATE TABLE permits(
        id TEXT PRIMARY KEY,
        maintenance TEXT NOT NULL REFERENCES maintenances(id),
        state TEXT NOT NULL CHECK(state IN ('issued','active','closed','revoked')),
        issued INTEGER NOT NULL,
        started INTEGER,
        ended INTEGER,
        evidence TEXT NOT NULL,
        reason TEXT NOT NULL DEFAULT ''
    );
    CREATE UNIQUE INDEX one_open_permit ON permits(maintenance) WHERE state IN ('issued','active');
    CREATE TABLE booking_changes(
        id TEXT PRIMARY KEY,
        booking TEXT NOT NULL REFERENCES commitments(id),
        maintenance TEXT,
        changed INTEGER NOT NULL,
        previous_amount INTEGER NOT NULL,
        amount INTEGER NOT NULL,
        previous_end INTEGER NOT NULL,
        end INTEGER NOT NULL,
        previous_route TEXT,
        route TEXT,
        authority TEXT NOT NULL,
        reason TEXT NOT NULL
    );
    CREATE TABLE receipts(
        id TEXT PRIMARY KEY,
        booking TEXT NOT NULL REFERENCES commitments(id),
        start INTEGER NOT NULL,
        end INTEGER NOT NULL CHECK(end>start),
        revision INTEGER NOT NULL CHECK(revision>0),
        signed INTEGER NOT NULL,
        body TEXT NOT NULL,
        reason TEXT NOT NULL,
        UNIQUE(booking,start,end,revision)
    );
    CREATE INDEX receipt_zone ON receipts(booking,start,end);
    CREATE TABLE audit(
        serial INTEGER PRIMARY KEY,
        tick INTEGER NOT NULL,
        kind TEXT NOT NULL,
        subject TEXT NOT NULL,
        detail TEXT NOT NULL
    );
    CREATE TABLE cases(
        id TEXT PRIMARY KEY,
        district TEXT NOT NULL,
        category TEXT NOT NULL,
        related TEXT,
        opened INTEGER NOT NULL,
        state TEXT NOT NULL CHECK(state IN ('open','assigned','closed')),
        assigned TEXT,
        closed INTEGER,
        opened_context TEXT NOT NULL,
        closed_context TEXT
    );
    CREATE INDEX case_district ON cases(district,state,opened);
    CREATE UNIQUE INDEX active_case ON cases(district,category)
       WHERE state IN ('open','assigned');
    CREATE TABLE case_notes(
        id TEXT PRIMARY KEY REFERENCES operations(id) DEFERRABLE INITIALLY DEFERRED,
        case_id TEXT NOT NULL REFERENCES cases(id),
        time INTEGER NOT NULL,
        operator TEXT NOT NULL,
        note TEXT NOT NULL
    );
    CREATE INDEX audit_subject ON audit(subject,serial);
"""

OBJECT_COLUMNS = {
    "operations": ("payload", "result"),
    "packets": ("data",),
    "commitments": ("evidence",),
    "transfers": ("proof",),
    "receipts": ("body",),
    "maintenances": ("plan", "evidence"),
    "permits": ("evidence",),
    "audit": ("detail",),
}


class Store:
    def __init__(self, path):
        self.path = Path(path)
        self.db = sqlite3.connect(self.path, isolation_level=None, timeout=5)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.execute("PRAGMA busy_timeout=5000")

    def close(self):
        self.db.close()

    @contextmanager
    def transaction(self, write=True):
        self.db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        try:
            yield
            self.db.execute("COMMIT")
        except BaseException:
            if self.db.in_transaction:
                self.db.execute("ROLLBACK")
            raise

    def create(self, site, config, tick):
        with self.transaction():
            exists = self.one("SELECT 1 FROM sqlite_master WHERE name='station'")
            if exists:
                reject("already-initialized", "该数据库已安装站点")
            for statement in SCHEMA.split(";"):
                if statement.strip():
                    self.db.execute(statement)
            self.db.execute("INSERT INTO station VALUES(1,?,?,?)", (site, canonical(config), tick))
            self.log(tick, "initialized", site, {"tick": tick})

    def configuration(self):
        installed = self.one("SELECT 1 FROM sqlite_master WHERE name='station'")
        if not installed:
            reject("not-initialized", "请先安装站点")
        return json.loads(self.one("SELECT configuration FROM station")["configuration"])

    def one(self, query, args=()):
        result = self.db.execute(query, args).fetchone()
        return dict(result) if result is not None else None

    def all(self, query, args=()):
        return [dict(row) for row in self.db.execute(query, args)]

    def current_tick(self):
        return self.one("SELECT tick FROM station")["tick"]

    def set_tick(self, tick):
        self.db.execute("UPDATE station SET tick=?", (tick,))

    def log(self, tick, kind, subject, detail):
        self.db.execute(
            "INSERT INTO audit(tick,kind,subject,detail) VALUES(?,?,?,?)",
            (tick, kind, subject, canonical(detail)),
        )

    def operation(self, request_id):
        return self.decoded("operations", self.one("SELECT * FROM operations WHERE id=?", (request_id,)))

    def record_operation(self, request_id, tick, payload, result):
        self.db.execute(
            "INSERT INTO operations VALUES(?,?,?,?)",
            (request_id, tick, canonical(payload), canonical(result)),
        )

    def history(self, subject=None, since=0, limit=100):
        if subject is None:
            rows = self.all("SELECT * FROM audit WHERE serial>? ORDER BY serial LIMIT ?", (since, limit))
        else:
            rows = self.all(
                "SELECT * FROM audit WHERE subject=? AND serial>? ORDER BY serial LIMIT ?",
                (subject, since, limit),
            )
        return [self.decoded("audit", row) for row in rows]

    @staticmethod
    def decoded(table, row):
        if row is None:
            return None
        for field in OBJECT_COLUMNS[table]:
            row[field] = json.loads(row[field])
        return row

    @classmethod
    def decoded_table(cls, table, rows):
        return [cls.decoded(table, dict(row)) for row in rows]

