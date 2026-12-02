from __future__ import annotations

import argparse
import json
from pathlib import Path
import sqlite3
import sys

from .model import DomainError, array, mapping, reject
from .service import Station


QUERIES = ("quote", "station", "district", "device", "transfer", "calendar", "energy",
           "receipt", "receipts", "commands", "history", "handoff", "statement", "trace",
           "case", "cases", "signals", "check", "forecast", "windows", "routes",
           "maintenance", "maintenances", "permit")


def _from_pairs(items):
    value = {}
    for key, item in items:
        if key in value:
            reject("format", f"JSON 字段 {key} 重复")
        value[key] = item
    return value


def _unexpected_constant(constant):
    reject("format", f"JSON 含无效常量 {constant}")


def decode(raw):
    try:
        return json.loads(raw, object_pairs_hook=_from_pairs, parse_constant=_unexpected_constant)
    except json.JSONDecodeError as failure:
        reject("json", f"JSON 第 {failure.lineno} 行第 {failure.colno} 列无效")


def read_json(location):
    if location == "-":
        return decode(sys.stdin.read())
    try:
        return decode(Path(location).read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        reject("missing-file", f"文件不存在：{location}")
    except UnicodeDecodeError:
        reject("encoding", f"文件不是 UTF-8：{location}")


def emit(value, compact=False, output=None):
    output = sys.stdout if output is None else output
    print(json.dumps(value, ensure_ascii=False, sort_keys=True, indent=None if compact else 2), file=output)


def parser():
    command = argparse.ArgumentParser(prog="python -m heatsite", description="合成地热站联调")
    command.add_argument("--db", default="station.sqlite3", help="本地 SQLite 文件")
    command.add_argument("--compact", action="store_true", help="每次返回一行 JSON")
    sub = command.add_subparsers(dest="command", required=True)

    init = sub.add_parser("init", help="安装站点配置")
    init.add_argument("site", help="站点配置 JSON，- 从标准输入读取")
    init.add_argument("--tick", type=int, default=0, help="初始仿真时刻")

    submit = sub.add_parser("submit", help="办理一个操作")
    submit.add_argument("input")
    batch = sub.add_parser("batch", help="按同一事务办理一批操作")
    batch.add_argument("input")

    query = sub.add_parser("query", help="读取当前站点与证据")
    query.add_argument("name", choices=QUERIES)
    query.add_argument("input", nargs="?", default=None)

    scenario = sub.add_parser("exercise", help="在一次性工作区运行合成站点过程")
    scenario.add_argument("input")
    return command


def exercise(spec):
    data = mapping(spec, "演练", ("configuration", "sequence"), ("tick",))
    from tempfile import TemporaryDirectory

    records = []
    with TemporaryDirectory(prefix="heatsite-") as scratch:
        location = Path(scratch) / "exercise.sqlite3"
        Station.install(location, data["configuration"], data.get("tick", 0))
        with Station.opened(location) as station:
            for action in array(data["sequence"], "演练阶段", 400):
                spec = mapping(action, "演练阶段", optional=("operation", "query", "body", "error"))
                expected = spec.get("error")
                if ("operation" in spec) == ("query" in spec):
                    reject("format", "阶段需要 operation 或 query")
                try:
                    if "operation" in spec:
                        item = station.submit(spec["operation"])
                    else:
                        item = station.query(spec["query"], spec.get("body", {}))
                except DomainError as failure:
                    if expected != failure.code:
                        raise
                    item = {"expected_error": failure.code, "message": str(failure)}
                else:
                    if expected is not None:
                        reject("scenario-expectation", f"需要报告 {expected}，却办理成功")
                records.append(item)
            station_summary = station.query("station", {})
    return {"scenario": records, "station": station_summary}


def run(args):
    if args.command == "init":
        return Station.install(args.db, read_json(args.site), args.tick)
    if args.command == "exercise":
        return exercise(read_json(args.input))
    with Station.opened(args.db) as station:
        if args.command == "submit":
            return station.submit(read_json(args.input))
        if args.command == "batch":
            return station.submit_many(read_json(args.input))
        raw = read_json(args.input) if args.input is not None else {}
        return station.query(args.name, raw)


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        result = run(args)
    except DomainError as failure:
        emit({"error": failure.code, "message": str(failure)}, args.compact, sys.stderr)
        return 2
    except sqlite3.OperationalError as failure:
        details = str(failure)
        category = "busy" if "locked" in details or "busy" in details else "storage"
        emit({"error": category, "message": details}, args.compact, sys.stderr)
        return 3
    except OSError as failure:
        emit({"error": "io", "message": str(failure)}, args.compact, sys.stderr)
        return 3
    emit(result, args.compact)
    return 0

