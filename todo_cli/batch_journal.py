"""批次日志与只读核对。调用方在同一把批次锁内核对、提交和标记结果。"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
import time
from collections import Counter
from dataclasses import fields

from .changes import EDITABLE, Change, create, remove, update
from .client import valid_tasks, valid_version
from .domain import fmt_time, is_deleted
from .errors import DomainError
from .state_store import PrivateStore
from .task_ops import sub_items

_BATCH = re.compile(r"batch-([0-9]{19})-[0-9a-f]{16}")
_PLAN = tuple(f.name for f in fields(Change))
_ITEM = {*_PLAN, "status", "operation_id"}
_FINAL = {"verified", "unchanged"}
_RETRYABLE = {"pending", "skipped", "failed"}
_UNCERTAIN = {"in_flight", "unknown", "mismatch", "unverified"}
_STATUSES = _FINAL | _RETRYABLE | _UNCERTAIN
_SECRETS = {
    "authorization",
    "password",
    "cookie",
    "credentials",
    "apikey",
    "secret",
    "tokenfingerprint",
}


def _require(ok, message="批次日志格式或变更计划无效"):
    if not ok:
        raise DomainError(message)


def _label(value):
    return isinstance(value, str) and bool(value) and value.strip() == value and value.isprintable()


def _encode(value):
    # 规范编码也用于区分 JSON 中的 false、0 与 0.0，避免普通字典比较漏报变化。
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False).encode()
    except (TypeError, ValueError, RecursionError, OverflowError):
        raise DomainError("批次日志含无法保存的值") from None


def _check_fields(value):
    if isinstance(value, dict):
        for key, child in value.items():
            _require(isinstance(key, str))
            name = re.sub(r"[^a-z]", "", key.lower())
            _require(name not in _SECRETS and not name.endswith("token"), "批次不能包含凭证")
            _check_fields(child)
    elif isinstance(value, list):
        for child in value:
            _check_fields(child)
    else:
        _require(value is None or type(value) in (str, int, float, bool))


def _check_id(task_id, uid):
    _require(_label(task_id) and not task_id.startswith("preview-"))
    match = re.fullmatch(r"tid_([0-9]+)[a-zA-Z0-9]{6}_[0-9]+", task_id)
    _require(not match or match[1] == str(uid), "任务 ID 与当前账号不符")


def _check_owner(task, uid):
    _check_id(task.get("taskId"), uid)
    owner = task.get("userId", uid)
    _require(type(owner) in (int, str) and str(owner) == str(uid), "任务账号不符")


def _check_values(values, *, original=False):
    if original:
        # 云端旧值允许空字段与整数开关。未修改的子任务保留原文，不进行有损转换。
        values = {k: v for k, v in values.items() if v is not None}
        for key in ("complete", "delete", "deleting"):
            flag = values.get(key, False)
            _require(type(flag) in (bool, int) and flag in (0, 1))
    for key in ("taskDescribe", "standbyStr2"):
        if key in values:
            _require(isinstance(values[key], str))
    if not original and "standbyStr2" in values:
        sub_items(values)
    if not original and "complete" in values:
        _require(type(values["complete"]) is bool)
    for key in ("standbyInt1", "snowAssess", "todoTime", "reminderTime"):
        if key in values:
            _require(valid_version(values[key]))
    _require(values.get("snowAssess", 0) <= 5)
    for key in ("todoTime", "reminderTime"):
        try:
            fmt_time(values.get(key, 0))
        except (ValueError, OverflowError, OSError):
            raise DomainError("批次任务日期无效") from None


def _change(item):
    return Change(**{k: item[k] for k in _PLAN})


def _validate_item(item, uid):
    """从允许的修改字段重算整个待发对象，连同未修改的服务端字段一起比对。"""
    _require(isinstance(item, dict) and item.keys() in (_ITEM, _ITEM | {"ack_version"}))
    status, operation = item["status"], item["operation_id"]
    _require(isinstance(status, str) and status in _STATUSES)
    if operation is not None:
        _require(isinstance(operation, str) and re.fullmatch(r"[A-Za-z0-9_-]+", operation))
    change = _change(item)
    before, task, expected = change.before, change.task, change.expected
    _require(isinstance(task, dict) and isinstance(expected, dict) and _label(change.action))
    if "ack_version" in item:
        _require(status in _UNCERTAIN | {"verified"} and valid_version(item["ack_version"]))
        _require(valid_version(task.get("version")) and item["ack_version"] >= task["version"])
    _require((status == "unchanged") == (not expected))
    _check_owner(task, uid)
    _require(isinstance(task.get("taskContent"), str) and task["taskContent"].strip())
    _require(valid_version(task.get("updateTime")))
    if before is None:
        if change.source_id is not None:
            _check_id(change.source_id, uid)
            _require(change.source_id != change.id)
        _require(expected.keys() <= {*EDITABLE, "delete"} and expected.get("delete") is False)
        _check_values(expected)
        fresh = create(change.id, uid, {k: v for k, v in expected.items() if k != "delete"})
        fresh.task["createTime"] = task["updateTime"]
    else:
        _require(isinstance(before, dict) and change.source_id is None)
        _check_owner(before, uid)
        _require(valid_version(before.get("version")) and not is_deleted(before))
        _require(isinstance(before.get("taskContent"), str) and before["taskContent"].strip())
        _require(before.get("status", "sync") == "sync")
        _check_values(before, original=True)
        if task.get("status") == "delete":
            fresh = remove(before)
        else:
            _require(expected.keys() <= set(EDITABLE))
            _check_values(expected)
            fresh = update(before, expected)
    fresh.task["updateTime"] = task["updateTime"]
    _require(_encode([fresh.task, fresh.expected]) == _encode([task, expected]))


def _identity(task):
    title, due = task.get("taskContent"), task.get("todoTime")
    if (
        not isinstance(title, str)
        or not title.strip()
        or (due is not None and not valid_version(due))
    ):
        return None
    return title.strip().casefold(), due or 0


def _classify(change, status, remote, names, sources, ack_version=None):
    if status in _FINAL:
        return status, "已核验，跳过" if status == "verified" else "无需变更，跳过"
    live = remote.get(change.id)
    deleting = change.task["status"] == "delete"
    # 仅接受明确的删除标记。找不到目标时，不把缺失记录当作删除凭据。
    if live is not None and (deleting or not is_deleted(live)):
        floor = change.task["version"]
        version = live.get("version") if deleting else live.get("version", floor)
        current = valid_version(version) and (version > floor if deleting else version >= floor)
        if ack_version is not None:
            current = current and valid_version(live.get("version")) and version >= ack_version
        elif status in _UNCERTAIN:
            current = current and version > floor
        if current and change.verify([live]):
            return "verified", "远端已符合计划"
    if status in _UNCERTAIN:
        return "blocked", "上次写入可能已提交，远端未能确认，禁止重放"
    if change.before is not None:
        if live is None or is_deleted(live):
            return "conflict", "原任务不存在或正在删除"
        if _encode(live) != _encode(change.before):
            return "conflict", "原任务版本或内容已变化"
    else:
        if live is not None:
            return "conflict", "新增任务 ID 已被占用"
        if change.source_id:
            source = remote.get(change.source_id)
            if (source is not None and source.get("delete") is not True) or sources[
                change.source_id
            ] > 1:
                return "conflict", "原任务已恢复或计划重复重建"
        if None in names:
            return "conflict", "远端标题或日期无效，无法可靠查重"
        if names[_identity(change.task)] > 1:
            return "conflict", "远端或本批次已有同名同日任务"
    return "ready", "未提交，且当前状态符合计划前提"


class BatchJournal:
    """按账号及 API 地址隔离；文件校验与权限由 PrivateStore 提供。"""

    def __init__(self, credentials, api_base, store=None):
        self._uid = credentials.user_id
        _require(type(self._uid) is int and self._uid > 0, "批次账号无效")
        _require(_label(api_base) and api_base.rstrip("/"), "批次 API 地址无效")
        self._api_hash = hashlib.sha256(api_base.rstrip("/").encode()).hexdigest()
        self._prefix = f"batch_{self._uid}_{self._api_hash}_"
        self._credentials = credentials
        self._store = PrivateStore() if store is None else store

    def _key(self, batch_id):
        _require(isinstance(batch_id, str) and _BATCH.fullmatch(batch_id), "批次 ID 无效")
        return self._prefix + batch_id

    def _metadata(self, batch_id):
        return {
            "schema_version": 1,
            "batch_id": batch_id,
            "user_id": self._uid,
            "api_hash": self._api_hash,
            "created_at": int(_BATCH.fullmatch(batch_id)[1]) // 1_000_000,
        }

    def _validate(self, batch_id, data):
        meta = self._metadata(batch_id)
        _require(isinstance(data, dict) and data.keys() == meta.keys() | {"command", "items"})
        _require(
            all(type(data[k]) is type(v) and data[k] == v for k, v in meta.items()),
            "批次版本、账号、API 或 ID 不匹配",
        )
        _require(_label(data["command"]) and isinstance(data["items"], list) and data["items"])
        raw = _encode(data)
        token = self._credentials.token
        if token:
            secret = _encode(token)
            _require(
                secret not in raw and (len(token) < 8 or secret[1:-1] not in raw),
                "批次不能包含当前登录凭证",
            )
        _check_fields(data)
        ids = set()
        for item in data["items"]:
            _validate_item(item, self._uid)
            key = item["task"]["taskId"]
            _require(key not in ids, "批次含重复任务 ID")
            ids.add(key)
        _require(
            not any(item["source_id"] in ids for item in data["items"]), "重建来源与批次目标冲突"
        )

    def create(self, plans: list[Change], command: str) -> str:
        _require(isinstance(plans, list) and plans and all(isinstance(p, Change) for p in plans))
        batch_id = f"batch-{time.time_ns():019d}-{secrets.token_hex(8)}"
        key = self._key(batch_id)
        items = []
        for plan in plans:
            item = {k: getattr(plan, k) for k in _PLAN}
            item.update(operation_id=None, status="pending" if plan.expected else "unchanged")
            items.append(item)
        data = dict(self._metadata(batch_id), command=command, items=items)
        self._validate(batch_id, data)
        with self._store.lock(key):
            _require(self._store.read(key) is None, "批次 ID 冲突")
            self._store.write(key, data)
        return batch_id

    def load(self, batch_id) -> dict:
        data = self._store.read(self._key(batch_id))
        _require(data is not None, "当前账号和服务下找不到该批次")
        self._validate(batch_id, data)
        return data

    def plans(self, batch_id) -> list[Change]:
        return [_change(item) for item in self.load(batch_id)["items"]]

    def list_pending(self) -> list[dict]:
        summaries = []
        for key in sorted(self._store.keys(self._prefix), reverse=True):
            data = self.load(key[len(self._prefix) :])
            counts = Counter(item["status"] for item in data["items"])
            remaining = sum(n for status, n in counts.items() if status not in _FINAL)
            if remaining:
                summary = {k: data[k] for k in ("batch_id", "command", "created_at")}
                summary.update(total=len(data["items"]), remaining=remaining, counts=dict(counts))
                summaries.append(summary)
        return summaries

    def lock(self, batch_id):
        return self._store.lock(self._key(batch_id))

    def mark(self, batch_id, index: int, status: str, *, operation_id=None) -> None:
        """failed 仅供调用方明确确认未提交时使用。中断或响应丢失必须用 unknown。"""
        self.mark_many(batch_id, [(index, status, operation_id)])

    def mark_many(self, batch_id, changes, *, versions=None):
        """Persist all in-flight IDs before sending any part of one HTTP request."""
        data = self.load(batch_id)
        for index, status, operation_id in changes:
            self._transition(data, index, status, operation_id)
            if versions and index in versions:
                data["items"][index]["ack_version"] = versions[index]
        self._validate(batch_id, data)
        self._store.write(self._key(batch_id), data)

    @staticmethod
    def _transition(data, index, status, operation_id):
        _require(type(index) is int and 0 <= index < len(data["items"]), "批次序号无效")
        _require(isinstance(status, str) and status in _STATUSES, "批次状态无效")
        item = data["items"][index]
        old = item["status"]
        if old in _FINAL:
            _require(status == old, "已结束的批次项不能重置")
        elif old in _UNCERTAIN:
            _require(
                status in (old, "verified")
                or (old == "in_flight" and status in _UNCERTAIN | {"failed"}),
                "提交结果未确认，不能重置为可重试状态",
            )
        item["status"] = status
        if operation_id is not None or (old in _RETRYABLE and status == "in_flight"):
            item["operation_id"] = operation_id

    def reconcile(self, batch_id, tasks: list[dict], *, persist=False) -> list[dict]:
        """传入当前账号的完整稳定快照。仅 persist=True 会保存新核验通过的项。"""
        _require(type(persist) is bool, "persist 必须为布尔值")
        data = self.load(batch_id)
        _require(valid_tasks(tasks), "核对快照含无效或重复任务 ID")
        remote = {}
        for task in tasks:
            _check_owner(task, self._uid)
            remote[task["taskId"]] = task
        additions = [i for i in data["items"] if i["before"] is None]
        names = Counter(_identity(i["task"]) for i in additions)
        sources = Counter(i["source_id"] for i in additions)
        if any(i["status"] in _RETRYABLE for i in additions):
            names.update(_identity(t) for t in tasks if t.get("delete") is not True)
        rows, changed = [], False
        for index, item in enumerate(data["items"]):
            change = _change(item)
            status, reason = _classify(
                change, item["status"], remote, names, sources, item.get("ack_version")
            )
            rows.append({"index": index, "task_id": change.id, "status": status, "reason": reason})
            if persist and status == "verified" and item["status"] != status:
                item["status"] = status
                changed = True
        if changed:
            self._store.write(self._key(batch_id), data)
        return rows
