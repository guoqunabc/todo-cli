"""任务领域逻辑、日期解析，以及带一致性保证的服务层。"""

from __future__ import annotations

import random
import re
import string
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from . import network
from .cache import SnapshotCache
from .client import (
    AmbiguousWriteError,
    ApiError,
    ProtocolError,
    RateLimitError,
    TodoClient,
    check_owners,
    valid_acks,
    valid_categories,
    valid_tasks,
    valid_version,
)
from .credentials import Credentials
from .dates import (
    _parse_chinese_datetime,
    day_range,
    local_timezone,
    parse_due,
    parse_remind,
)
from .errors import (
    AmbiguousTaskError,
    DomainError,
    InputError,
    MutationRejectedError,
    SnapshotConsistencyError,
    TaskNotFoundError,
    WriteOutcomeUnknownError,
    WriteVerificationError,
)
from .selection import find_task, short_id

# Keep old module imports working after splitting parser and selection logic.
__all__ = [
    "AmbiguousTaskError",
    "DomainError",
    "InputError",
    "MutationOutcome",
    "MutationRejectedError",
    "SnapshotConsistencyError",
    "TaskNotFoundError",
    "TodoService",
    "WriteOutcomeUnknownError",
    "WriteVerificationError",
    "_parse_chinese_datetime",
    "_parse_sublist",
    "_sublist_progress",
    "day_range",
    "find_task",
    "fmt_date",
    "fmt_time",
    "gen_task_id",
    "is_active",
    "is_deleted",
    "local_timezone",
    "parse_due",
    "parse_remind",
    "render_table",
    "short_id",
]

_BASE62 = string.ascii_letters + string.digits


@dataclass(frozen=True)
class MutationOutcome:
    task_id: str
    version: int | None
    verified: bool
    recovered_from_ambiguous: bool = False
    warning: str | None = None


class TodoService:
    def __init__(
        self,
        credentials: Credentials,
        client: TodoClient | None = None,
        cache: SnapshotCache | None = None,
    ):
        self.last_cache_warning: str | None = None
        self.credentials = credentials
        self.client = client or TodoClient(credentials)
        self.cache = cache or SnapshotCache(credentials, self.client.api_base)

    def snapshot_fetch(self, *, persist: bool = True) -> list[dict]:
        self.last_cache_warning = None
        server_version = self.client.get_current_version()
        if not valid_version(server_version):
            raise ProtocolError("服务端任务版本无效")
        if not persist and isinstance(self.cache, SnapshotCache):
            cached = self.cache.load(server_version, tighten=False)
        else:
            cached = self.cache.load(server_version)
        hit = valid_tasks(cached)
        network.cache_result("tasks", hit)
        if hit:
            check_owners(cached, self.credentials.user_id)
            return cached
        return self.snapshot_full(expected_version=server_version, persist=persist)

    def snapshot_full(
        self,
        *,
        expected_version: int | None = None,
        max_attempts: int = 3,
        persist: bool = True,
        min_version: int = 0,
    ) -> list[dict]:
        self.last_cache_warning = None
        version_before = (
            expected_version if expected_version is not None else self.client.get_current_version()
        )
        if not valid_version(version_before) or not valid_version(min_version):
            raise ProtocolError("任务快照版本无效")
        # 已观察到的版本和写入确认版本都是下限。旧副本连续返回同一版本也不能通过。
        floor = max(min_version, version_before)
        for _ in range(max(1, max_attempts)):
            tasks = self.client.get_tasks()
            if not valid_tasks(tasks):
                raise ProtocolError("任务列表无效，taskId 必须是唯一非空字符串")
            check_owners(tasks, self.credentials.user_id)
            version_after = self.client.get_current_version()
            if not valid_version(version_after):
                raise ProtocolError("服务端任务版本无效")
            if version_before == version_after and version_after >= floor:
                if persist:
                    try:
                        self.cache.save(version_after, tasks)
                    except (OSError, ValueError, RecursionError) as exc:
                        self.last_cache_warning = f"任务已读取，但本地缓存写入失败: {exc}"
                return tasks
            floor = max(floor, version_after)
            version_before = version_after
        raise SnapshotConsistencyError(
            f"未取得版本至少为 {floor} 的稳定快照，未保存不一致的任务快照",
            "其他设备可能正在连续修改任务，请稍后重试",
        )

    def categories(self, *, refresh: bool = False, persist: bool = True) -> dict[int, dict]:
        categories = None
        if not refresh:
            try:
                load = getattr(self.cache, "load_categories", None)
                if load is not None:
                    categories = load()
            except (OSError, ValueError, RecursionError):
                pass  # 损坏或不可读的缓存按未命中处理。
        hit = valid_categories(categories)
        if not refresh:
            network.cache_result("categories", hit)
        if not hit:
            categories = self.client.get_categories()
            if not valid_categories(categories):
                raise ProtocolError("服务端分类列表无效")
            if persist:
                try:
                    save = getattr(self.cache, "save_categories", None)
                    if save is not None:
                        save(categories)
                except (OSError, ValueError, RecursionError) as exc:
                    self.last_cache_warning = f"分类已读取，但本地缓存写入失败: {exc}"
        return {category["categoryId"]: category for category in categories}

    def mutate(
        self,
        task: dict,
        verify: Callable[[list[dict]], bool],
        *,
        on_ack: Callable[[int], None] | None = None,
    ) -> MutationOutcome:
        if not valid_tasks([task]):
            raise ProtocolError("待写入任务缺少 taskId")
        check_owners([task], self.credentials.user_id)
        task_id = task["taskId"]
        previous = task.get("version")
        floor = previous if valid_version(previous) else 0

        try:
            acknowledgements = self.client.push_tasks([task])
            acknowledgement = self._validate_ack(acknowledgements, task_id)
            if acknowledgement["version"] < floor:
                raise ProtocolError("服务端确认版本低于原任务版本")
        except (AmbiguousWriteError, ProtocolError) as exc:
            return self._reconcile_uncertain_write(
                task_id, verify, exc, min_version=floor, deleting=is_deleted(task)
            )
        version_value = acknowledgement["version"]
        if on_ack is not None:
            on_ack(version_value)

        try:
            tasks = self.snapshot_full(min_version=version_value)
            remote = next((item for item in tasks if item["taskId"] == task_id), None)
            if (
                remote is not None
                and "version" in remote
                and (not valid_version(remote["version"]) or remote["version"] < version_value)
            ):
                raise SnapshotConsistencyError("远端任务版本无效或低于写入确认版本")
        except (ApiError, DomainError) as exc:
            self.cache.invalidate()
            if on_ack is not None and isinstance(exc, RateLimitError):
                # The caller already has the receipt. Preserve the structured cooldown as well.
                raise
            return MutationOutcome(
                task_id=task_id,
                version=version_value,
                verified=False,
                warning=f"云端已提交，但缓存刷新失败: {exc}",
            )

        if not verify(tasks):
            self.cache.invalidate()
            raise WriteVerificationError(
                "服务端已确认提交，但刷新后的任务状态与预期不一致",
                "没有自动重试写入，请先用 todo show/search 检查远端状态",
            )
        return MutationOutcome(
            task_id=task_id,
            version=version_value,
            verified=True,
            warning=self.last_cache_warning,
        )

    def _reconcile_uncertain_write(
        self,
        task_id: str,
        verify: Callable[[list[dict]], bool],
        cause: Exception,
        *,
        min_version: int = 0,
        deleting: bool = False,
    ) -> MutationOutcome:
        try:
            tasks = self.snapshot_full(min_version=min_version)
        except (ApiError, DomainError) as verify_exc:
            self.cache.invalidate()
            raise WriteOutcomeUnknownError(
                "写请求没有取得可信响应，远端状态也暂时无法核验",
                "为避免重复任务，CLI 没有自动重放；网络恢复后先搜索该任务",
            ) from verify_exc
        remote = next((item for item in tasks if item.get("taskId") == task_id), None)
        version = remote.get("version") if remote else None
        # Absence is sufficient only after a trusted deletion receipt. An absent
        # object or stale tombstone after a lost response must never unblock a batch.
        if deleting and not (
            remote
            and remote.get("delete") is True
            and valid_version(version)
            and version > min_version
        ):
            self.cache.invalidate()
            raise WriteOutcomeUnknownError(
                "未取得可信删除回执，也未找到更新的删除标记",
                "请人工核对。任务消失不足以证明本次删除成功，不要重发。",
            ) from cause
        if verify(tasks):
            return MutationOutcome(
                task_id=task_id,
                version=version if valid_version(version) else None,
                verified=True,
                recovered_from_ambiguous=True,
                warning=self.last_cache_warning,
            )
        self.cache.invalidate()
        raise WriteOutcomeUnknownError(
            "写请求没有取得可信响应，远端暂未出现目标状态",
            "为避免重复写入，CLI 没有自动重放；稍后先搜索或查看该任务",
        ) from cause

    @staticmethod
    def _validate_ack(acknowledgements: list[dict], task_id: str) -> dict:
        if not valid_acks(acknowledgements, {task_id}):
            raise ProtocolError("服务端写入确认格式无效或未唯一匹配目标任务")
        acknowledgement = acknowledgements[0]
        if acknowledgement["succeed"] is False:
            raise MutationRejectedError(
                "服务端拒绝任务写入",
                "检查字段语义或应用版本是否变化",
            )
        return acknowledgement


def gen_task_id(user_id: int) -> str:
    random_part = "".join(random.choice(_BASE62) for _ in range(6))
    return f"tid_{user_id}{random_part}_{int(time.time() * 1000)}"


def fmt_time(milliseconds: int) -> str:
    if not milliseconds:
        return ""
    return datetime.fromtimestamp(milliseconds / 1000, local_timezone()).strftime("%Y-%m-%d %H:%M")


def fmt_date(milliseconds: int) -> str:
    if not milliseconds:
        return ""
    return datetime.fromtimestamp(milliseconds / 1000, local_timezone()).strftime("%Y-%m-%d")


def is_deleted(task: dict) -> bool:
    return bool(task.get("delete") or task.get("deleting") or task.get("status") == "delete")


def is_active(task: dict) -> bool:
    return not is_deleted(task) and not task.get("complete")


def _parse_sublist(
    value: str | None,
    *,
    collapse_whitespace: bool = True,
) -> list[tuple[bool, str]]:
    if not value:
        return []
    items: list[tuple[bool, str]] = []
    for match in re.finditer(r"-\s*\[([ xX])\]\s*(.*?)(?=\[end\]|$)", value, re.DOTALL):
        title = match.group(2).strip()
        if collapse_whitespace:
            title = re.sub(r"\s+", " ", title)
        if title:
            items.append((match.group(1).lower() == "x", title))
    return items


def _sublist_progress(value: str | None) -> str:
    items = _parse_sublist(value)
    if not items:
        return ""
    completed = sum(1 for done, _ in items if done)
    return f"[{completed}/{len(items)}]"


def render_table(
    tasks: list[dict],
    show_id: bool = True,
    show_subtasks: bool = False,
    categories: dict[int, dict] | None = None,
) -> str:
    if not tasks:
        return "(无任务)"
    category_map = categories or {}
    rows: list[str] = []
    for task in tasks:
        mark = "✔" if task.get("complete") else "·"
        date = fmt_date(task.get("todoTime", 0)) or "          "
        reminder = fmt_time(task.get("reminderTime", 0))
        content = (task.get("taskContent") or "").replace("\n", " ").strip()
        prefix = f"{short_id(task['taskId'])}  " if show_id else ""
        metadata: list[str] = []
        category_id = task.get("standbyInt1") or 0
        if category_id and category_id in category_map:
            metadata.append(f"[{category_map[category_id]['categoryName']}]")
        progress = _sublist_progress(task.get("standbyStr2"))
        if progress:
            metadata.append(progress)
        parts = [f"{prefix}{mark} {date}"]
        if metadata:
            parts.append(" ".join(metadata))
        parts.append(content)
        line = "  ".join(parts)
        if reminder:
            line += f"  ⏰ {reminder}"
        rows.append(line)
        if show_subtasks:
            for completed, title in _parse_sublist(task.get("standbyStr2")):
                rows.append(f"    - [{'x' if completed else ' '}] {title}")
    return "\n".join(rows)
