from __future__ import annotations

from dataclasses import dataclass
from typing import Any
import json
import re


class DomainError(ValueError):
    def __init__(self, code: str, detail: str):
        super().__init__(detail)
        self.code = code


def reject(code: str, detail: str):
    raise DomainError(code, detail)


def identifier(value: Any, field: str) -> str:
    if type(value) is not str or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", value) is None:
        reject("format", f"{field} 必须是 1–64 位标识符")
    return value


def integer(value: Any, field: str, minimum: int = 0, maximum: int = 1_000_000_000_000) -> int:
    if type(value) is not int or not minimum <= value <= maximum:
        reject("format", f"{field} 必须是 {minimum} 到 {maximum} 的整数")
    return value


def text(value: Any, field: str) -> str:
    if type(value) is not str or not value.strip() or len(value) > 200:
        reject("format", f"{field} 必须是非空文本（至多 200 字）")
    return value


def choice(value: Any, field: str, allowed):
    if value not in allowed:
        reject("format", f"{field} 的值不在允许范围内")
    return value


def mapping(value: Any, field: str, required=(), optional=()) -> dict:
    if type(value) is not dict:
        reject("format", f"{field} 必须是对象")
    missing = set(required) - value.keys()
    extra = value.keys() - set(required) - set(optional)
    if missing or extra:
        reject("format", f"{field} 缺少 {sorted(missing)}，未知 {sorted(extra)}")
    return value


def array(value: Any, field: str, maximum: int = 200) -> list:
    if type(value) is not list or len(value) > maximum:
        reject("format", f"{field} 必须是数组（至多 {maximum} 项）")
    return value


def canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def hour_end(tick: int, step: int) -> int:
    return (tick // step + 1) * step


@dataclass(frozen=True, slots=True)
class Span:
    start: int
    end: int

    def __post_init__(self):
        if self.start >= self.end:
            reject("window", "时间窗须有正长度")

    @classmethod
    def read(cls, data):
        values = array(data, "时间窗", 2)
        if len(values) != 2:
            reject("window", "时间窗需要两个端点")
        return cls(integer(values[0], "开始"), integer(values[1], "结束"))

    def overlaps(self, other: Span) -> bool:
        return self.start < other.end and other.start < self.end

    def includes(self, tick: int) -> bool:
        return self.start <= tick < self.end

    def contains(self, other: Span) -> bool:
        return self.start <= other.start and other.end <= self.end

    def pair(self) -> list[int]:
        return [self.start, self.end]


@dataclass(frozen=True, slots=True)
class Band:
    low: int
    high: int

    def __post_init__(self):
        if self.low > self.high:
            reject("format", "下界不能大于上界")

    @classmethod
    def read(cls, data, field, minimum=0, maximum=1_000_000_000_000):
        values = array(data, field, 2)
        if len(values) != 2:
            reject("format", f"{field} 需要两个端点")
        return cls(*(integer(v, field, minimum, maximum) for v in values))

    def pair(self) -> list[int]:
        return [self.low, self.high]

    def intersection(self, other: Band) -> Band | None:
        low = max(self.low, other.low)
        high = min(self.high, other.high)
        return Band(low, high) if low <= high else None

    def total(self, other: Band) -> Band:
        return Band(self.low + other.low, self.high + other.high)


@dataclass(frozen=True, slots=True)
class Evidence:
    ok: bool
    code: str
    refs: tuple[str, ...] = ()
    detail: str = ""

    def as_dict(self):
        return {"ok": self.ok, "code": self.code, "refs": list(self.refs), "detail": self.detail}

    def require(self):
        if not self.ok:
            reject(self.code, self.detail)
        return self

