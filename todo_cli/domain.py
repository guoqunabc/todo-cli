"""任务领域逻辑、日期解析，以及带一致性保证的服务层。"""

from __future__ import annotations

import os
import random
import re
import string
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .cache import SnapshotCache
from .client import AmbiguousWriteError, ApiError, ProtocolError, TodoClient
from .credentials import Credentials


_BASE62 = string.ascii_letters + string.digits


class DomainError(RuntimeError):
    def __init__(self, message: str, hint: str | None = None):
        super().__init__(message)
        self.hint = hint


class InputError(DomainError):
    pass


class TaskNotFoundError(DomainError):
    pass


class AmbiguousTaskError(DomainError):
    def __init__(self, query: str, candidates: list[dict]):
        super().__init__(f"匹配多条任务: {query}")
        self.candidates = candidates


class SnapshotConsistencyError(DomainError):
    pass


class MutationRejectedError(DomainError):
    pass


class WriteOutcomeUnknownError(DomainError):
    pass


class WriteVerificationError(DomainError):
    pass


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
        self.credentials = credentials
        self.client = client or TodoClient(credentials)
        self.cache = cache or SnapshotCache(credentials, self.client.api_base)
        self.last_cache_warning: str | None = None

    def snapshot_fetch(self) -> list[dict]:
        server_version = self.client.get_current_version()
        cached = self.cache.load(server_version)
        if cached is not None:
            return cached
        return self.snapshot_full(expected_version=server_version)

    def snapshot_full(
        self,
        *,
        expected_version: int | None = None,
        max_attempts: int = 3,
    ) -> list[dict]:
        self.last_cache_warning = None
        version_before = (
            expected_version
            if expected_version is not None
            else self.client.get_current_version()
        )
        for _ in range(max(1, max_attempts)):
            tasks = self.client.get_tasks()
            version_after = self.client.get_current_version()
            if version_before == version_after:
                try:
                    self.cache.save(version_after, tasks)
                except OSError as exc:
                    self.last_cache_warning = f"任务已读取，但本地缓存写入失败: {exc}"
                return tasks
            version_before = version_after
        raise SnapshotConsistencyError(
            "同步期间服务端版本持续变化，未保存不一致的任务快照",
            "其他设备可能正在连续修改任务，请稍后重试",
        )

    def categories(self) -> dict[int, dict]:
        result: dict[int, dict] = {}
        for category in self.client.get_categories():
            category_id = category.get("categoryId")
            if isinstance(category_id, int):
                result[category_id] = category
        return result

    def mutate(
        self,
        task: dict,
        verify: Callable[[list[dict]], bool],
    ) -> MutationOutcome:
        task_id = task.get("taskId")
        if not isinstance(task_id, str) or not task_id:
            raise ProtocolError("待写入任务缺少 taskId")

        try:
            acknowledgements = self.client.push_tasks([task])
        except (AmbiguousWriteError, ProtocolError) as exc:
            return self._reconcile_uncertain_write(task_id, verify, exc)

        try:
            acknowledgement = self._validate_ack(acknowledgements, task_id)
        except ProtocolError as exc:
            return self._reconcile_uncertain_write(task_id, verify, exc)
        version = acknowledgement.get("version")
        version_value = version if isinstance(version, int) else None

        try:
            tasks = self.snapshot_full()
        except (ApiError, DomainError) as exc:
            self.cache.invalidate()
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
    ) -> MutationOutcome:
        try:
            tasks = self.snapshot_full()
        except (ApiError, DomainError) as verify_exc:
            self.cache.invalidate()
            raise WriteOutcomeUnknownError(
                "写请求没有取得可信响应，远端状态也暂时无法核验",
                "为避免重复任务，CLI 没有自动重放；网络恢复后先搜索该任务",
            ) from verify_exc
        if verify(tasks):
            remote = next((item for item in tasks if item.get("taskId") == task_id), None)
            version = remote.get("version") if isinstance(remote, dict) else None
            return MutationOutcome(
                task_id=task_id,
                version=version if isinstance(version, int) else None,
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
        matches = [
            acknowledgement
            for acknowledgement in acknowledgements
            if isinstance(acknowledgement, dict)
            and acknowledgement.get("taskId") == task_id
        ]
        if len(matches) != 1:
            raise ProtocolError(f"服务端确认列表没有唯一匹配 taskId: {task_id}")
        acknowledgement = matches[0]
        if acknowledgement.get("succeed") is not True:
            raise MutationRejectedError(
                f"服务端拒绝任务写入: {acknowledgement}",
                "检查字段语义或应用版本是否变化",
            )
        return acknowledgement


def gen_task_id(user_id: int) -> str:
    random_part = "".join(random.choice(_BASE62) for _ in range(6))
    return f"tid_{user_id}{random_part}_{int(time.time() * 1000)}"


def local_timezone() -> ZoneInfo | None:
    """Use the configured IANA zone, or let datetime use the system's local rules."""
    name = os.environ.get("TODO_CLI_TZ")
    if not name:
        return None
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise InputError(
            f"无法加载 TODO_CLI_TZ 指定的时区: {name!r}",
            "请指定有效的 IANA 时区，如 Asia/Shanghai，或取消设置以使用系统时区",
        ) from exc


def parse_due(value: str) -> int:
    value = value.strip()
    zone = local_timezone()
    today = datetime.now(zone).replace(hour=0, minute=0, second=0, microsecond=0, fold=0)
    try:
        if value in ("today", "今天"):
            due = today
        elif value in ("tomorrow", "明天"):
            due = today + timedelta(days=1)
        elif re.fullmatch(r"[+-]\d+", value):
            due = today + timedelta(days=int(value))
        elif re.fullmatch(r"\d{4}[-/]\d{1,2}[-/]\d{1,2}", value):
            due = datetime.strptime(value.replace("/", "-"), "%Y-%m-%d").replace(tzinfo=zone)
        elif re.fullmatch(r"\d{1,2}[-/]\d{1,2}", value):
            month, day = (int(part) for part in re.split(r"[-/]", value))
            due = today.replace(month=month, day=day)
            if due < today:
                due = due.replace(year=due.year + 1)
        else:
            raise ValueError
    except ValueError as exc:
        raise InputError(
            f"无法解析日期: {value}",
            "支持 today/tomorrow/+3/-1/2026-05-07/05-07",
        ) from exc
    return int(due.timestamp() * 1000)


_DAY_WORDS = {
    "今天": (0, ""), "今晚": (0, "晚上"), "今夜": (0, "晚上"), "今晨": (0, "早上"),
    "明天": (1, ""), "明晚": (1, "晚上"), "明早": (1, "早上"),
    "后天": (2, ""), "大后天": (3, ""),
}
_WEEKDAY_NAMES = {"一": 0, "二": 1, "三": 2, "四": 3, "五": 4, "六": 5, "天": 6, "日": 6}


def _parse_chinese_datetime(text: str, now: datetime) -> tuple[str, int, int]:
    today = now.replace(hour=0, minute=0, second=0, microsecond=0, fold=0)
    base_date: datetime | None = None
    has_time = False
    hour, minute = 0, 0
    implicit_period = ""

    for keyword, (offset, hinted_period) in sorted(_DAY_WORDS.items(), key=lambda item: -len(item[0])):
        if keyword in text:
            base_date = today + timedelta(days=offset)
            implicit_period = hinted_period
            text = text.replace(keyword, "")
            break

    if base_date is None:
        weekday_match = re.search(r"(下周|本周|周)([一二三四五六天日])", text)
        if weekday_match:
            target = _WEEKDAY_NAMES[weekday_match.group(2)]
            current = today.weekday()
            delta = (target - current) % 7
            if weekday_match.group(1) == "下周":
                delta = delta or 7
                if delta < 7:
                    delta += 7
            elif weekday_match.group(1) == "周" and delta == 0:
                delta = 7
            base_date = today + timedelta(days=delta)
            text = text.replace(weekday_match.group(0), "")

    period = implicit_period
    for word in ("上午", "早上", "早", "下午", "傍晚", "晚上", "夜里", "中午"):
        if word in text:
            period = word
            text = text.replace(word, "", 1)
            break

    def shift(value: int) -> int:
        if period in ("下午", "傍晚", "晚上", "夜里") and value < 12:
            return value + 12
        if period == "中午" and value < 6:
            return value + 12
        return value

    hour_minute = re.search(r"(\d{1,2}):(\d{2})", text)
    if hour_minute:
        hour, minute = shift(int(hour_minute.group(1))), int(hour_minute.group(2))
        text = text.replace(hour_minute.group(0), "")
        has_time = True
    else:
        hour_point = re.search(r"(\d{1,2})\s*点(?:\s*(\d{1,2})\s*分)?(?:半)?", text)
        if hour_point:
            hour = shift(int(hour_point.group(1)))
            minute = int(hour_point.group(2)) if hour_point.group(2) else 0
            if "半" in hour_point.group(0):
                minute = 30
            text = text.replace(hour_point.group(0), "")
            has_time = True
        elif period:
            defaults = {
                "上午": 9, "早上": 8, "早": 8, "下午": 14, "傍晚": 18,
                "晚上": 19, "夜里": 21, "中午": 12,
            }
            hour = defaults[period]
            has_time = True

    todo_time = 0
    reminder_time = 0
    if base_date or has_time:
        if not 0 <= hour <= 23 or not 0 <= minute <= 59:
            raise InputError(f"时间超出范围: {hour:02d}:{minute:02d}")
        if base_date is None:
            base_date = today
            if base_date.replace(hour=hour, minute=minute) < now:
                base_date = today + timedelta(days=1)
        todo_time = int(base_date.timestamp() * 1000)
        if has_time:
            reminder_time = int(base_date.replace(hour=hour, minute=minute).timestamp() * 1000)

    text = re.sub(r"\s+", " ", text).strip(" ，,。.")
    return text, todo_time, reminder_time


def parse_remind(value: str, base_due_ms: int = 0) -> int:
    value = value.strip()
    zone = local_timezone()
    now = datetime.now(zone)
    try:
        iso_match = re.fullmatch(r"(\d{4}-\d{2}-\d{2})[ T](\d{1,2}):(\d{2})", value)
        if iso_match:
            date_text, hour, minute = iso_match.groups()
            reminder = datetime.strptime(date_text, "%Y-%m-%d").replace(
                hour=int(hour), minute=int(minute), tzinfo=zone,
            )
            return int(reminder.timestamp() * 1000)
        hour_match = re.fullmatch(r"(\d{1,2}):(\d{2})", value)
        if hour_match:
            hour, minute = (int(part) for part in hour_match.groups())
            if base_due_ms:
                base = datetime.fromtimestamp(base_due_ms / 1000, zone)
                reminder = base.replace(hour=hour, minute=minute, second=0, microsecond=0)
            else:
                reminder = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
                if reminder < now:
                    reminder += timedelta(days=1)
            return int(reminder.timestamp() * 1000)
    except ValueError as exc:
        raise InputError(f"提醒时间超出范围: {value}") from exc
    raise InputError(f"无法解析提醒时间: {value}", "支持 HH:MM 或 YYYY-MM-DD HH:MM")


def find_task(tasks: list[dict], query: str) -> dict:
    exact = next((task for task in tasks if task.get("taskId") == query), None)
    if exact:
        return exact
    candidates = [
        task for task in tasks
        if query in str(task.get("taskId", ""))
    ]
    if len(candidates) == 1:
        return candidates[0]
    if not candidates:
        lowered = query.lower()
        candidates = [
            task for task in tasks
            if lowered in (task.get("taskContent") or "").lower()
            and not task.get("delete")
        ]
    if len(candidates) == 1:
        return candidates[0]
    if not candidates:
        raise TaskNotFoundError(f"未找到任务: {query}", "试试 todo search <关键词>")
    raise AmbiguousTaskError(query, candidates)


def fmt_time(milliseconds: int) -> str:
    if not milliseconds:
        return ""
    return datetime.fromtimestamp(milliseconds / 1000, local_timezone()).strftime("%Y-%m-%d %H:%M")


def fmt_date(milliseconds: int) -> str:
    if not milliseconds:
        return ""
    return datetime.fromtimestamp(milliseconds / 1000, local_timezone()).strftime("%Y-%m-%d")


def short_id(task_id: str) -> str:
    match = re.match(r"tid_\d+([A-Za-z0-9]{6})_\d+$", task_id)
    return match.group(1) if match else task_id


def is_active(task: dict) -> bool:
    return not task.get("delete") and not task.get("complete")


def day_range(when: datetime) -> tuple[int, int]:
    start = when.replace(hour=0, minute=0, second=0, microsecond=0, fold=0)
    end = start + timedelta(days=1)
    return int(start.timestamp() * 1000), int(end.timestamp() * 1000)


def _parse_sublist(
    value: str | None, *, collapse_whitespace: bool = True,
) -> list[tuple[bool, str]]:
    if not value:
        return []
    items: list[tuple[bool, str]] = []
    for match in re.finditer(r"-\s*\[([ xX])\]\s*(.*?)(?=\[end\]|$)", value, re.S):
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
