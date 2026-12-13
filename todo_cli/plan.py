"""Stateless preview constraints for ordinary writes, not pending batch recovery."""

from __future__ import annotations

import hashlib
import json

from .changes import Change
from .client import valid_version
from .errors import ConflictError, InputError

_FLAGS = (
    "check_duplicate",
    "overdue",
    "force",
    "no_parse",
    "keep_reminder",
    "shift_reminder",
    "clear_remind",
    "clear_due",
    "clear_cat",
)


def _item(change: Change) -> dict:
    # Bind both the reviewed before/after values and the actual outgoing payload.
    # In particular, expected alone does not contain the soft-delete flags.
    summary = change.summary()
    task = change.task.copy()
    task.pop("updateTime", None)
    if change.before is None and task.get("status") == "add":
        summary.pop("task_id")
        for key in ("taskId", "createTime", "syncTime"):
            task.pop(key, None)
    return {"summary": summary, "task": task}


def fingerprint(service, plans: list[Change], args) -> str | None:
    """Return a deterministic preview ID, or None without a usable scope/version.

    No service calls or persistence. Use resolved IDs and dates, not query text,
    filenames, credentials or display/confirmation flags. --bind-account only
    selects the service; --expect-version is checked separately by the planner.
    Keep unchanged entries and list order so a changed selection invalidates approval.
    """
    if service is None:
        return None
    uid = getattr(getattr(service, "credentials", None), "user_id", None)
    base = getattr(getattr(service, "client", None), "api_base", None)
    if (
        type(uid) is not int
        or uid <= 0
        or not isinstance(base, str)
        or not base.rstrip("/").strip()
    ):
        return None
    for change in plans:
        before = change.before
        if before is not None and (
            not valid_version(before.get("version"))
            or not before.get("taskId")
            or before["taskId"] != change.id
        ):
            return None

    payload = {
        "schema": "todo-cli/write-plan/v1",
        "user_id": uid,
        "api_base": base.rstrip("/"),
        "command": args.cmd,
        "action": getattr(args, "action", None),
        "batch_size": getattr(args, "batch_size", None),
        "flags": {key: getattr(args, key, False) for key in _FLAGS},
        "category_names": getattr(args, "category_names", {}),
        "changes": [_item(change) for change in plans],
    }
    try:
        raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise InputError("计划包含无效数据，无法生成计划 ID") from exc
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def check(service, plans: list[Change], args) -> str | None:
    """Return the current ID; a supplied --plan-id must match exactly, even for no-ops."""
    current = fingerprint(service, plans, args)
    requested = getattr(args, "plan_id", None)
    if requested is not None and (current is None or requested != current):
        raise ConflictError("计划 ID 不匹配或无法核验，请重新预览并确认")
    return current
