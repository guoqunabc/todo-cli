"""Build and verify task changes without performing any network or disk I/O."""

from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import datetime

from .domain import (
    _parse_chinese_datetime,
    _parse_sublist,
    fmt_date,
    fmt_time,
    is_deleted,
    local_timezone,
    parse_due,
    parse_remind,
)
from .errors import InputError

EDITABLE = (
    "taskContent",
    "taskDescribe",
    "todoTime",
    "reminderTime",
    "standbyInt1",
    "snowAssess",
    "standbyStr2",
    "complete",
)
LABELS = dict(
    zip(
        EDITABLE,
        ("标题", "描述", "日期", "提醒", "分类 ID", "重要程度", "子任务", "已完成"),
        strict=False,
    )
)
LABELS["delete"] = "删除"


def nonblank(value: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise InputError("任务标题或查询条件不能为空")
    return value.strip()


def positive(value: str) -> int:
    result = int(value)
    if result <= 0:
        raise ValueError("请输入正整数")
    return result


def parse_content(content, due=None, remind=None, no_parse=False):
    content = nonblank(content)
    date = parse_due(due) if due is not None else 0
    alarm = parse_remind(remind, date) if remind is not None else 0
    if not no_parse and due is None and remind is None:
        title, date, alarm = _parse_chinese_datetime(content, datetime.now(local_timezone()))
        if date or alarm:
            if not title:
                raise InputError("解析时间后标题为空，请补充标题或使用 --no-parse")
            content = nonblank(title)
    return {"taskContent": content, "todoTime": date, "reminderTime": alarm}


def display(field, value):
    if field in ("todoTime", "reminderTime"):
        return (fmt_date if field == "todoTime" else fmt_time)(value) or "无"
    if isinstance(value, bool):
        return "是" if value else "否"
    return "无" if value is None or value == "" else str(value)


def matches_field(key, actual, expected):
    if key == "complete":
        # Older snapshots may represent the boolean switch as integer 0/1.
        return type(actual) in (bool, int) and actual == expected
    if key == "snowAssess":
        return type(actual) is int and actual == expected
    if actual == expected:
        return True
    if key in ("taskDescribe", "standbyStr2") and expected == "" and actual is None:
        return True
    if key == "standbyStr2" and isinstance(actual, str) and isinstance(expected, str):
        items = _parse_sublist(expected, collapse_whitespace=False)
        return bool(items) and _parse_sublist(actual, collapse_whitespace=False) == items
    return False


@dataclass(frozen=True)
class Change:
    before: dict | None
    task: dict
    expected: dict
    action: str
    source_id: str | None = None

    @property
    def id(self):
        return self.task["taskId"]

    def verify(self, tasks):
        remote = next((t for t in tasks if t.get("taskId") == self.id), None)
        if self.task["status"] == "delete":
            return remote is None or remote.get("delete") is True
        return (
            remote is not None
            and not is_deleted(remote)
            and all(matches_field(k, remote.get(k), v) for k, v in self.expected.items())
        )

    def summary(self):
        old = self.before or {}
        return {
            "task_id": self.id,
            "action": self.action,
            "title": self.task["taskContent"],
            "before_version": old.get("version"),
            **({"source_id": self.source_id} if self.source_id else {}),
            "changes": {
                key: {"before": old.get(key), "after": value}
                for key, value in self.expected.items()
            },
        }

    def describe(self):
        lines = [f"{self.action}  {self.task['taskContent']}  ({self.id})"]
        if self.before is not None and self.before.get("version") is not None:
            lines.append(f"  当前版本: {self.before['version']}")
        for key, value in self.expected.items():
            if self.before is None and key in ("delete", "taskContent"):
                continue
            prefix = "" if self.before is None else display(key, self.before.get(key)) + " → "
            lines.append(f"  {LABELS.get(key, key)}: {prefix}{display(key, value)}")
        return "\n".join(lines)


def create(task_id, user_id, fields, action="新增", *, source_id=None):
    now = int(time.time() * 1000)
    task = {
        "taskId": task_id,
        "userId": user_id,
        "taskDescribe": "",
        "status": "add",
        "complete": False,
        "delete": False,
        "version": 0,
        "createTime": now,
        "updateTime": now,
        "syncTime": 0,
        "todoTime": 0,
        "reminderTime": 0,
        "taskSort": 100.0,
        "standbyInt1": 0,
        "snowAdd": 0,
        "snowAssess": 0,
        "standbyStr1": None,
        "standbyStr2": None,
        "standbyStr3": None,
        "standbyStr4": None,
    }
    task.update(fields)
    expected = {
        key: task[key]
        for key in ("taskContent", "todoTime", "reminderTime", "standbyInt1", "delete")
    }
    expected.update(fields)
    return Change(None, task, expected, action, source_id)


def update(before, fields, action="更新"):
    changed = {k: v for k, v in fields.items() if before.get(k) != v}
    task = dict(before, **changed, status="update", updateTime=int(time.time() * 1000))
    return Change(before, task, changed, action)


def remove(before):
    task = dict(
        before, status="delete", delete=True, deleting=True, updateTime=int(time.time() * 1000)
    )
    return Change(before, task, {"delete": True}, "删除")
