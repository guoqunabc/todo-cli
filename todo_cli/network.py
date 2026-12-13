"""Passive, machine-local CLI metrics. No account identity, request data or raw errors."""

from __future__ import annotations

import time
from collections import Counter
from contextlib import contextmanager
from contextvars import ContextVar

from .errors import DomainError
from .state_store import PrivateStore

_KEY = "network"
_EVENT_LIMIT = 20
_MAX_EVENT_MS = 253402214400000  # Leave a day for local timezone conversion at datetime.max.
_ENDPOINTS = {
    "/todoList/getCurrentVersion": "getCurrentVersion",
    "/todoList/syncGetData": "syncGetData",
    "/todoList/getCategoryList": "getCategoryList",
    "/todoList/syncPushData": "syncPushData",
}
_NAMES = (*_ENDPOINTS.values(), "other")
_KINDS = ("tasks", "categories")
_COUNTERS = {
    *_NAMES,
    "request_ns",
    "wait_ns",
    "waits",
    "rate_limited",
    "tasks_hit",
    "tasks_miss",
    "categories_hit",
    "categories_miss",
}
_current: ContextVar[dict | None] = ContextVar("network_metrics", default=None)


def _empty():
    return {"schema": 1, "counts": Counter(), "events": [], "cooldown_until": 0}


def _number(value):
    return type(value) is int and 0 <= value < 2**63


def _valid_event(event):
    return (
        isinstance(event, dict)
        and set(event) == {"time", "endpoint", "retry_after"}
        and _number(event["time"])
        and event["time"] < _MAX_EVENT_MS
        and event["endpoint"] in _NAMES
        and (event["retry_after"] is None or _number(event["retry_after"]))
    )


def _merged(store):
    # Validate even checksummed data before displaying it or carrying it into another write.
    data = store.read(_KEY)
    if data is None:
        data = _empty()
    counts, events = data.get("counts"), data.get("events")
    if not (
        set(data) == set(_empty())
        and type(data["schema"]) is int
        and data["schema"] == 1
        and isinstance(counts, dict)
        and counts.keys() <= _COUNTERS
        and all(_number(n) for n in counts.values())
        and isinstance(events, list)
        and len(events) <= _EVENT_LIMIT
        and all(_valid_event(event) for event in events)
        and _number(data["cooldown_until"])
    ):
        raise DomainError("本机网络统计格式无效")
    data["counts"] = Counter(counts)
    delta = _current.get()
    if delta is not None:
        data["counts"].update(delta["counts"])
        data["cooldown_until"] = max(data["cooldown_until"], delta["cooldown_until"])
        data["events"] = sorted(events + delta["events"], key=lambda e: e["time"])[-_EVENT_LIMIT:]
    return data


@contextmanager
def collect(*, enabled=True):
    """Collect in memory only. The CLI decides whether the observation can be committed."""
    token = _current.set(_empty() if enabled else None)
    try:
        yield
    finally:
        _current.reset(token)


def flush() -> None:
    delta = _current.get()
    if delta and delta["counts"]:
        store = PrivateStore()
        with store.lock(_KEY):
            store.write(_KEY, _merged(store))
        _current.set(None)


def cache_result(kind: str, hit: bool) -> None:
    """Report a cache lookup, not an explicit refresh. Outside collection this is a no-op."""
    data = _current.get()
    if data is not None and kind in _KINDS and type(hit) is bool:
        data["counts"][kind + ("_hit" if hit else "_miss")] += 1


@contextmanager
def measure(path: str | None = None):
    """Time a single HTTP attempt, or actual retry sleep if path is omitted."""
    data = _current.get()
    if data is None:
        yield
        return
    counts = data["counts"]
    counts["waits" if path is None else _ENDPOINTS.get(path, "other")] += 1
    start = time.monotonic_ns()
    try:
        yield
    finally:
        counts["wait_ns" if path is None else "request_ns"] += time.monotonic_ns() - start


def rate_limited(path: str, retry_after: int | None) -> None:
    data = _current.get()
    if data is None:
        return
    now = time.time_ns() // 1_000_000
    data["counts"]["rate_limited"] += 1
    if retry_after:
        data["cooldown_until"] = max(data["cooldown_until"], now + retry_after * 1000)
    data["events"].append(
        {
            "time": now,
            "endpoint": _ENDPOINTS.get(path, "other"),
            "retry_after": retry_after,
        }
    )
    del data["events"][:-_EVENT_LIMIT]


def snapshot() -> dict:
    """Include the ongoing doctor probe. Timestamps are Unix ms; Retry-After is in seconds."""
    data = _merged(PrivateStore())
    counts = data["counts"]
    remaining = max(0, data["cooldown_until"] - time.time_ns() // 1_000_000)
    cache = {}
    for kind in _KINDS:
        hits, misses = counts[kind + "_hit"], counts[kind + "_miss"]
        total = hits + misses
        cache[kind] = {"hits": hits, "misses": misses, "hit_rate": hits / total if total else None}
    by_endpoint = {name: counts[name] for name in _NAMES if counts[name]}
    return {
        "requests": sum(by_endpoint.values()),
        "by_endpoint": by_endpoint,
        "request_ms": round(counts["request_ns"] / 1_000_000, 3),
        "waits": counts["waits"],
        "wait_ms": round(counts["wait_ns"] / 1_000_000, 3),
        "rate_limited": counts["rate_limited"],
        "cache": cache,
        "cooldown_until": data["cooldown_until"] if remaining else None,
        "cooldown_remaining": (remaining + 999) // 1000,
        "events": data["events"],
    }
