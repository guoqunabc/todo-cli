"""按完整 ID、显示短码、标题关键词的顺序选择唯一任务。"""

from __future__ import annotations

import re

from .errors import AmbiguousTaskError, InputError, TaskNotFoundError

_TASK_ID = re.compile(r"tid_[0-9]+([A-Za-z0-9]{6})_[0-9]+")


def short_id(task_id: str) -> str:
    match = _TASK_ID.fullmatch(task_id)
    return match.group(1) if match else task_id


def find_task(tasks: list[dict], query: str) -> dict:
    query = query.strip()
    if not query:
        raise InputError("任务 ID 或关键词不能为空")

    # 已完成任务仍允许撤销。已删除 ID 不应回退到恰好提及它的其他标题。
    exact, codes, titles = [], [], []
    deleted_id = False
    keyword = query.casefold()
    for task in tasks:
        task_id = task.get("taskId")
        if not isinstance(task_id, str) or not task_id.strip():
            continue
        full_match = task_id == query
        code_match = len(query) == 6 and short_id(task_id) == query
        if task.get("delete") or task.get("deleting") or task.get("status") == "delete":
            deleted_id |= full_match or code_match
            continue
        if full_match:
            exact.append(task)
        elif code_match:
            codes.append(task)
        elif isinstance(task.get("taskContent"), str) and keyword in task["taskContent"].casefold():
            titles.append(task)

    candidates = exact or codes
    if not candidates and not deleted_id and not keyword.startswith("tid_"):
        candidates = [t for t in titles if t["taskContent"].strip().casefold() == keyword] or titles
    if not candidates:
        raise TaskNotFoundError(f"未找到任务: {query}", "试试 todo search <关键词>")
    if len(candidates) > 1:
        raise AmbiguousTaskError(query, candidates)
    return candidates[0]
