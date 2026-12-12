"""延期及子任务编辑。只计算变更，不修改原任务或访问云端。"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

from .domain import local_timezone, parse_due
from .errors import InputError


def _target_date(when: str, base: date, today: date) -> date:
    when = when.strip()
    if re.fullmatch(r"\+[0-9]+", when):
        days = int(when)
        if not days:
            raise InputError("延期天数必须大于 0")
        return base + timedelta(days=days)
    if when in ("today", "今天"):
        return today
    if when in ("tomorrow", "明天"):
        return today + timedelta(days=1)
    if when in ("next-monday", "下周一"):
        return today + timedelta(days=7 - today.weekday())
    # 短日期也以调用方传入的今天为准，批量处理跨过午夜不会改变结果。
    if re.fullmatch(r"[0-9]{4}([-/])[0-9]{1,2}\1[0-9]{1,2}", when):
        return datetime.strptime(when.replace("/", "-"), "%Y-%m-%d").date()
    if re.fullmatch(r"[0-9]{1,2}[-/][0-9]{1,2}", when):
        month, day = map(int, when.replace("/", "-").split("-"))
        year = today.year + ((month, day) < (today.month, today.day))
        return date(year, month, day)
    raise InputError("无法解析延期日期，请用 +N、tomorrow、next-monday 或 YYYY-MM-DD")


def _milliseconds(task: dict, field: str) -> int:
    value = task.get(field)
    if value is None:
        return 0
    if type(value) is not int or value < 0:
        raise InputError(f"{field} 必须是非负整数毫秒时间戳")
    return value


def postpone_fields(task: dict, when: str, now: datetime) -> dict:
    """+N 相对原计划日，其他目标相对今天。提醒按日历日平移，保留本地钟点。"""
    if not isinstance(task, dict) or not isinstance(when, str) or not isinstance(now, datetime):
        raise InputError("请提供任务、延期日期和当前时间")
    due = _milliseconds(task, "todoTime")
    reminder = _milliseconds(task, "reminderTime")
    configured_zone = local_timezone()
    zone = configured_zone or now.tzinfo
    try:
        today = now.astimezone(zone).date() if zone and now.tzinfo else now.date()
        base = datetime.fromtimestamp(due // 1000, zone).date() if due else today
        target = _target_date(when, base, today)
        if configured_zone is None and now.tzinfo is not None:
            # 显式传入时区的时钟可能与系统时区不同。
            new_due = int(datetime.combine(target, time.min, zone).timestamp()) * 1000
        else:
            new_due = parse_due(target.isoformat())
        if new_due <= 0 or datetime.fromtimestamp(new_due // 1000, zone).date() != target:
            raise InputError("目标日期不存在或超出可用范围")
        changes = {"todoTime": new_due} if new_due != due else {}
        if reminder:
            seconds, ms = divmod(reminder, 1000)
            original = datetime.fromtimestamp(seconds, zone)
            if target == base:
                return changes  # 不重建重复出现的钟点，避免丢失 fold。
            shifted = original + (target - base)
            shifted_seconds = int(shifted.timestamp())
            # 春季跳时可能使目标钟点不存在，不能静默改成另一时间。
            if datetime.fromtimestamp(shifted_seconds, zone) != shifted:
                raise InputError("延期后的提醒时间在本地时区不存在")
            new_reminder = shifted_seconds * 1000 + ms
            if new_reminder <= 0:
                raise InputError("延期后的提醒时间超出可用范围")
            if new_reminder != reminder:
                changes["reminderTime"] = new_reminder
        return changes
    except (OverflowError, OSError, ValueError) as exc:
        raise InputError("延期日期或任务时间无效或超出范围") from exc


@dataclass
class _Item:
    mark: str
    gap: str
    title: str


_HEADER = re.compile(r"(\s*--?[ \t]*\[)([ xX])\](\s*)")
_INVALID_CHAR = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\ud800-\udfff]")
_RESERVED = re.compile(r"\[end\]|-\s*\[[ xX]\]", re.IGNORECASE)


def _check_title(title: str) -> str:
    if not isinstance(title, str) or not title.strip():
        raise InputError("子任务标题不能为空")
    if _RESERVED.search(title) or _INVALID_CHAR.search(title):
        raise InputError("子任务标题不能含 [end]、复选框标记或非法字符")
    return title.strip()


def _unpack(task: dict) -> tuple[list[str], list[_Item], str]:
    """把位置分隔符与可移动内容分开，保留原始空白、换行和可选末尾标记。"""
    if not isinstance(task, dict):
        raise InputError("任务格式无效")
    raw = task.get("standbyStr2")
    if raw is None or raw == "":
        return [], [], ""
    if not isinstance(raw, str):
        raise InputError("子任务清单必须是字符串")
    if _INVALID_CHAR.search(raw):
        raise InputError("子任务清单含非法字符")
    chunks = raw.split("[end]")
    suffix = ""
    if len(chunks) > 1 and not chunks[-1].strip():
        suffix = "[end]" + chunks.pop()
    starts, items = [], []
    trailing = ""
    for chunk in chunks:
        match = _HEADER.match(chunk)
        if not match or (not items and match[1].lstrip().startswith("--")):
            raise InputError("无法识别子任务清单格式，拒绝有损修改")
        body = chunk[match.end() :]
        starts.append(trailing + ("[end]" if items else "") + match[1])
        items.append(_Item(match[2], match[3], _check_title(body)))
        trailing = body[len(body.rstrip()) :]
    return starts, items, trailing + suffix


def sub_items(task: dict) -> list[dict]:
    """返回从 1 开始编号的子任务，保留标题内部的空格和换行。"""
    _, items, _ = _unpack(task)
    return [
        {"index": i, "title": item.title, "done": item.mark != " "} for i, item in enumerate(items, 1)
    ]


def _position(index: int, count: int) -> int:
    if type(index) is not int or not 1 <= index <= count:
        raise InputError(f"子任务序号无效（当前共 {count} 项，序号从 1 开始）")
    return index - 1


def edit_subtasks(task: dict, action: str, *, index=None, title=None, to=None) -> str:
    """返回可写入 standbyStr2 的完整字符串，move 的 to 为移动后的序号。"""
    if action not in ("add", "done", "undo", "rm", "move", "rename"):
        raise InputError("未知子任务操作")
    if (action != "move" and to is not None) or (action == "add" and index is not None):
        raise InputError("子任务操作不接受指定的序号参数")
    if action not in ("add", "rename") and title is not None:
        raise InputError("该子任务操作不接受标题")
    starts, items, suffix = _unpack(task)
    if action == "add":
        starts.append("[end] -- [" if items else "- [")
        items.append(_Item(" ", "", _check_title(title)))
    else:
        pos = _position(index, len(items))
        if action == "rm":
            items.pop(pos)
            if not items:
                return ""
            starts.pop(pos or 1)  # 删除首项时，保留首项专用的单横线前缀。
        elif action == "move":
            destination = _position(to, len(items))
            items.insert(destination, items.pop(pos))
        elif action == "rename":
            items[pos].title = _check_title(title)
        elif action == "undo":
            items[pos].mark = " "
        elif items[pos].mark == " ":
            items[pos].mark = "x"
    return (
        "".join(f"{start}{item.mark}]{item.gap}{item.title}" for start, item in zip(starts, items))
        + suffix
    )
