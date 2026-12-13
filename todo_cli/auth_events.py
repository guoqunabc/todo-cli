"""被动记录调用方提供的授权结果。观测间隔不代表凭证寿命。"""

from __future__ import annotations

import hashlib
import re
import secrets
import time

from .credentials import Credentials
from .errors import DomainError
from .state_store import PrivateStore

_MAX_EVENTS = 100
_FAILURES = ("auth", "network", "protocol")
_RESULTS = ("ok", *_FAILURES)
_REVOKED = "auth_revoked"
_RECOVERED = "auth_recovered"


def _empty_stats() -> dict:
    return {
        "first_seen": None,
        "last_seen": None,
        "last_result": None,
        "last_success": None,
        "last_failure": None,
        "last_failure_kind": None,
        "longest_gap": 0,
        "longest_success_gap": 0,
        "auth_invalid": False,
    }


def _record(stats: dict, result: str, now: int) -> dict:
    stats = stats.copy()
    if stats["first_seen"] is None:
        stats["first_seen"] = now
    else:
        stats["longest_gap"] = max(stats["longest_gap"], now - stats["last_seen"])
    stats.update(last_seen=now, last_result=result)
    if result == "ok":
        if stats["last_success"] is not None:
            stats["longest_success_gap"] = max(
                stats["longest_success_gap"], now - stats["last_success"]
            )
        stats.update(last_success=now, auth_invalid=False)
    else:
        stats.update(last_failure=now, last_failure_kind=result)
        if result == "auth":
            stats["auth_invalid"] = True
    return stats


def _count(value: object) -> bool:
    return type(value) is int and value >= 0


def _valid_stats(stats: dict) -> bool:
    if type(stats) is not dict or stats.keys() != _empty_stats().keys():
        return False
    first, last = stats["first_seen"], stats["last_seen"]
    success, failure = stats["last_success"], stats["last_failure"]
    result, kind = stats["last_result"], stats["last_failure_kind"]
    invalid = stats["auth_invalid"]
    if not (_count(first) and _count(last) and first <= last and type(invalid) is bool):
        return False
    if any(t is not None and not (_count(t) and first <= t <= last) for t in (success, failure)):
        return False
    gaps = (stats["longest_gap"], stats["longest_success_gap"])
    if not all(_count(g) and g <= last - first for g in gaps):
        return False
    if stats["longest_success_gap"] and (
        success is None or stats["longest_success_gap"] > success - first
    ):
        return False
    if failure is None:
        if kind is not None or invalid:
            return False
    elif kind not in _FAILURES:
        return False
    if result == "ok":
        return success == last and not invalid
    return result in _FAILURES and result == kind and failure == last and (result != "auth" or invalid)


def _valid_events(events: list, account: dict) -> bool:
    if type(events) is not list or len(events) > _MAX_EVENTS:
        return False
    ids = set()
    previous = None
    timestamp = account["first_seen"]
    for item in events:
        if type(item) is not dict or item.keys() != {"id", "time", "event", "pending_count"}:
            return False
        uid, at, event, count = item["id"], item["time"], item["event"], item["pending_count"]
        if not isinstance(uid, str) or not re.fullmatch("[0-9a-f]{32}", uid) or uid in ids:
            return False
        if not _count(at) or not timestamp <= at <= account["last_seen"]:
            return False
        if event not in (_REVOKED, _RECOVERED) or event == previous:
            return False
        if count is not None and not _count(count):
            return False
        ids.add(uid)
        previous, timestamp = event, at
    if previous == _RECOVERED and (
        account["last_success"] is None or account["last_success"] < timestamp
    ):
        return False
    return (previous == _REVOKED) == account["auth_invalid"]


class AuthEvents:
    """顶层统计按账号和 API 累计；current_credential 只统计当前凭证连续使用期。

    时间戳与间隔均为毫秒。longest_gap 统计相邻观测，longest_success_gap
    统计相邻成功。auth_invalid 为尚未恢复的明确告警，False 不保证授权有效。
    """

    def __init__(self, credentials: Credentials, api_base: str, store=None):
        if type(credentials.user_id) is not int or credentials.user_id <= 0:
            raise DomainError("授权观测账号无效")
        if not isinstance(api_base, str) or not api_base.rstrip("/").strip():
            raise DomainError("授权观测 API 地址无效")
        scope = f"{credentials.user_id}:{api_base.rstrip('/')}"
        self._scope = hashlib.sha256(scope.encode()).hexdigest()[:24]
        self._key = f"auth_{self._scope}"
        self._fingerprint = credentials.token_fingerprint
        self._store = PrivateStore() if store is None else store

    def _read(self) -> dict:
        state = self._store.read(self._key)
        if state is None:
            return {
                "schema": 1,
                "scope": self._scope,
                "fingerprint": self._fingerprint,
                "credential_changes": 0,
                "account": _empty_stats(),
                "current_credential": _empty_stats(),
                "events": [],
            }
        if not (
            type(state) is dict
            and state.keys()
            == {
                "schema",
                "scope",
                "fingerprint",
                "credential_changes",
                "account",
                "current_credential",
                "events",
            }
            and type(state["schema"]) is int
            and state["schema"] == 1
            and state["scope"] == self._scope
            and isinstance(state["fingerprint"], str)
            and re.fullmatch("[0-9a-f]{16}", state["fingerprint"])
            and _count(state["credential_changes"])
            and _valid_stats(state["account"])
            and _valid_stats(state["current_credential"])
            and _valid_events(state["events"], state["account"])
        ):
            raise DomainError("授权观测记录损坏或版本不兼容")
        account, current = state["account"], state["current_credential"]
        if (
            account["first_seen"] > current["first_seen"]
            or account["last_seen"] != current["last_seen"]
            or account["last_result"] != current["last_result"]
            or (current["auth_invalid"] and not account["auth_invalid"])
            or (not state["credential_changes"] and account != current)
        ):
            raise DomainError("授权观测记录不一致")
        return state

    def observe(self, result: str, *, pending_count: int | None = None) -> dict | None:
        """同一把锁内更新统计和通知；仅在迁移已写入后返回新通知。"""
        if type(result) is not str or result not in _RESULTS:
            raise ValueError("无效的授权观测结果")
        if pending_count is not None and not _count(pending_count):
            raise ValueError("待处理数量须为非负整数或 None")
        with self._store.lock(self._key):
            state = self._read().copy()
            account = state["account"]
            # 防止系统时钟回拨导致负间隔或通知乱序。
            now = max(time.time_ns() // 1_000_000, account["last_seen"] or 0)
            if state["fingerprint"] != self._fingerprint:
                state["fingerprint"] = self._fingerprint
                state["credential_changes"] += 1
                state["current_credential"] = _empty_stats()
            state["current_credential"] = _record(state["current_credential"], result, now)
            state["account"] = _record(account, result, now)
            notification = None
            if account["auth_invalid"] != state["account"]["auth_invalid"]:
                notification = {
                    "id": secrets.token_hex(16),
                    "time": now,
                    "event": _REVOKED if result == "auth" else _RECOVERED,
                    "pending_count": pending_count,
                }
                state["events"] = (state["events"] + [notification.copy()])[-_MAX_EVENTS:]
            self._store.write(self._key, state)
            return notification

    def status(self) -> dict:
        """未观测的新凭证显示空统计，读取本身不计为换证。"""
        state = self._read()
        current = state["current_credential"]
        if state["fingerprint"] != self._fingerprint:
            current = _empty_stats()
        return {
            **state["account"],
            "credential_changes": state["credential_changes"],
            "current_credential": {**current, "fingerprint": self._fingerprint},
        }

    def events(self, limit: int = 20) -> list[dict]:
        """按最新在前返回至多 100 条通知，读取不消费；Agent 可按 id 去重。"""
        if not _count(limit):
            raise ValueError("通知数量须为非负整数")
        return [item.copy() for item in self._read()["events"][::-1][:limit]]
