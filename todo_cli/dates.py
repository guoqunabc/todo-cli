"""计划日、提醒与任务标题中的中文时间表达式。"""

from __future__ import annotations

import os
import re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .errors import InputError

_DAY_WORDS = {
    "今早上": (0, "早上"),
    "明早上": (1, "早上"),
    "今晚上": (0, "晚上"),
    "明晚上": (1, "晚上"),
    "今天": (0, ""),
    "今晚": (0, "晚上"),
    "今夜": (0, "晚上"),
    "今早": (0, "早上"),
    "今晨": (0, "早上"),
    "明天": (1, ""),
    "明晚": (1, "晚上"),
    "明早": (1, "早上"),
    "后天": (2, ""),
    "大后天": (3, ""),
}
_WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
_WEEK = r"(?:下下|下|本|这)?(?:周|星期)[一二三四五六日天]"
_DATE = re.compile("|".join(sorted(_DAY_WORDS, key=len, reverse=True)) + "|" + _WEEK)
_PERIODS = {
    "凌晨": 1,
    "清晨": 6,
    "上午": 9,
    "早上": 8,
    "早晨": 8,
    "一早": 8,
    "早": 8,
    "下午": 14,
    "傍晚": 18,
    "晚上": 19,
    "夜里": 21,
    "中午": 12,
}
_DIGITS = "零〇一二两三四五六七八九十"
_TRANSLATE = str.maketrans(_DIGITS[:-1], "001223456789")
_NUM = rf"(?:\d+|[{_DIGITS}]+)"
_CLOCK = re.compile(
    rf"(?<![\d{_DIGITS}])(?:"
    r"(?P<hh>\d+)[:：](?P<mm>\d+)(?![\d:：])"
    rf"|(?P<hour>{_NUM})\s*(?:点(?!点|建议|意见|要求|原因|问题|注意事项)|时(?!段|区))"
    rf"(?:\s*(?P<part>半|一刻|三刻|整|{_NUM}\s*分|\d{{2,}}|[{_DIGITS}]{{2,}}|十))?钟?"
    r")"
)
# 单字「早」需要独立出现或紧接时刻，避免把早餐、提早、早点改写为提醒。
_PERIOD_WORDS = "|".join(word for word in _PERIODS if word != "早")
_PERIOD = re.compile(rf"{_PERIOD_WORDS}|(?<!\S)早(?!\S)")
_BEFORE_CLOCK = re.compile(rf"({_PERIOD_WORDS}|(?<!\S)早)\s*$")
_RELATIVE = re.compile(
    rf"(?<![\d.\-{_DIGITS}])(?:"
    rf"(?:(?P<hours>{_NUM})(?P<half>\.5|(?:\s*个)?半)?|(?P<half_only>半))(?:\s*个)?\s*小时"
    rf"(?:\s*(?P<extra>{_NUM})\s*分钟?)?"
    rf"|(?P<mins>{_NUM})\s*分钟?)\s*(?:以后|之后|后)"
)


def local_timezone() -> ZoneInfo | None:
    """未指定 IANA 时区时，由系统按目标日期决定本地时差。"""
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


def _midnight(when: datetime) -> datetime:
    return when.replace(hour=0, minute=0, second=0, microsecond=0, fold=0)


def _ms(when: datetime) -> int:
    return int(when.timestamp() * 1000)


def day_range(when: datetime) -> tuple[int, int]:
    start = _midnight(when)
    return _ms(start), _ms(start + timedelta(days=1))


def _weekday(today: datetime, weekday: int, weeks: int | None) -> datetime:
    # 周X：严格下一次；带限定词时，以本周一为锚点，允许本周已过的日期。
    delta = weekday - today.weekday()
    days = (delta % 7 or 7) if weeks is None else delta + weeks * 7
    return today + timedelta(days=days)


def _named_date(word: str, today: datetime) -> tuple[datetime, str]:
    if word in _DAY_WORDS:
        offset, period = _DAY_WORDS[word]
        return today + timedelta(days=offset), period
    word = word.replace("星期", "周").replace("天", "日")
    weeks = {"周": None, "本周": 0, "这周": 0, "下周": 1, "下下周": 2}
    return _weekday(today, "一二三四五六日".index(word[-1]), weeks[word[:-1]]), ""


def parse_due(value: str) -> int:
    value = value.strip().lower()
    today = _midnight(datetime.now(local_timezone()))
    try:
        if value in ("本周", "这周", "下周", "下下周"):
            value += "一"
        if _DATE.fullmatch(value):
            due, _ = _named_date(value, today)
        elif value in ("today", "tomorrow"):
            due = today + timedelta(days=int(value == "tomorrow"))
        elif re.fullmatch(r"[+-]\d+", value):
            due = today + timedelta(days=int(value))
        elif re.fullmatch(r"\d{4}[-/]\d{1,2}[-/]\d{1,2}", value):
            year, month, day = map(int, re.split(r"[-/]", value))
            due = today.replace(year=year, month=month, day=day)
        elif re.fullmatch(r"\d{1,2}[-/]\d{1,2}", value):
            month, day = map(int, re.split(r"[-/]", value))
            year = today.year + int((month, day) < (today.month, today.day))
            due = today.replace(year=year, month=month, day=day)
        else:
            prefix, _, name = value.rpartition("-")
            weeks = {"": None, "this": 0, "next": 1, "next-next": 2}
            if prefix not in weeks or value.startswith("-"):
                raise ValueError
            due = _weekday(today, _WEEKDAYS.index(name), weeks[prefix])
        return _ms(due)
    except (ValueError, OverflowError, OSError) as exc:
        raise InputError(
            f"无法解析日期: {value}",
            "支持 today/tomorrow/+3/-1/2026-05-07/05-07/本周一/下周五/next-monday",
        ) from exc


def _number(text: str) -> int:
    digits = text.translate(_TRANSLATE)
    tens = re.fullmatch(r"([1-9]?)十([0-9]?)", digits)
    if tens:
        return int(tens[1] or 1) * 10 + int(tens[2] or 0)
    if not digits.isdecimal() or len(digits) > 8:
        raise InputError(f"无法解析时间数字: {text}")
    return int(digits)


def _relative_minutes(match: re.Match) -> int:
    hours = _number(match["hours"] or "0")
    minutes = _number(match["mins"] or match["extra"] or "0")
    return hours * 60 + minutes + (30 if match["half"] or match["half_only"] else 0)


def _after(now: datetime, minutes: int) -> datetime:
    # 以实际经过时间计算，跨夏令时切换时也保持间隔。
    try:
        return datetime.fromtimestamp(now.timestamp() + minutes * 60, now.tzinfo)
    except (ValueError, OverflowError, OSError) as exc:
        raise InputError("相对提醒时间超出范围") from exc


def _clock_time(clock: re.Match | None, period: str) -> tuple[int, int]:
    if not clock:
        return _PERIODS[period], 0
    hour = _number(clock["hh"] or clock["hour"])
    if clock["mm"]:
        if len(clock["mm"]) != 2 or len(clock["hh"]) > 2:
            raise InputError(f"无法解析提醒时间: {clock[0]}")
        minute = _number(clock["mm"])
    else:
        part = clock["part"] or "整"
        minute = {"整": 0, "一刻": 15, "半": 30, "三刻": 45}.get(part)
        if minute is None:
            minute = _number(part.removesuffix("分").rstrip())
    if hour > 23 or minute > 59:
        raise InputError(f"时间超出范围: {hour:02d}:{minute:02d}")
    if (
        period in ("下午", "傍晚", "晚上", "夜里")
        and 0 < hour < 12
        or period == "中午"
        and 0 < hour < 6
    ):
        hour += 12
    elif period == "凌晨" and hour == 12:
        hour = 0
    elif period in ("晚上", "夜里") and hour == 12:
        hour = 24  # 当晚十二点指次日零点。
    return hour, minute


def _at_time(now: datetime, base: datetime | None, hour: int, minute: int) -> datetime:
    reminder = _midnight(base or now) + timedelta(hours=hour, minutes=minute)
    if base is None and reminder < now:
        reminder += timedelta(days=1)
    if datetime.fromtimestamp(reminder.timestamp(), reminder.tzinfo) != reminder:
        raise InputError(f"当地时间不存在: {reminder:%Y-%m-%d %H:%M}")
    return reminder


def _remove(text: str, match: re.Match) -> str:
    return text[: match.start()] + text[match.end() :]


def _extract_clock(text: str, period: str) -> tuple[str, re.Match | None, str]:
    for clock in _CLOCK.finditer(text):
        prefix = text[: clock.start()]
        explicit = _BEFORE_CLOCK.search(prefix)
        # 「买一点水果」「早一点出门」里的“一点”缺少明确的时间语境。
        if (
            clock[0] == "一点"
            and prefix
            and not prefix[-1].isspace()
            and (not explicit or explicit[1] == "早")
        ):
            continue
        if explicit:
            period = explicit[1]
            prefix = prefix[: explicit.start()]
        return prefix + text[clock.end() :], clock, period
    explicit = _PERIOD.search(text)
    if explicit:
        return _remove(text, explicit), None, explicit[0]
    return text, None, period


def _parse_chinese_datetime(text: str, now: datetime) -> tuple[str, int, int]:
    base = reminder = None
    period = ""
    relative = _RELATIVE.search(text)
    if relative:
        reminder = _after(now, _relative_minutes(relative))
        base = _midnight(reminder)
        text = _remove(text, relative)
    else:
        date = _DATE.search(text)
        if date:
            base, period = _named_date(date[0], _midnight(now))
            text = _remove(text, date)
        text, clock, period = _extract_clock(text, period)
        if clock or period:
            reminder = _at_time(now, base, *_clock_time(clock, period))
            base = _midnight(reminder)
    cleaned = re.sub(r"\s+", " ", text).strip(" ，,。.")
    return cleaned, _ms(base) if base else 0, _ms(reminder) if reminder else 0


def parse_remind(value: str, base_due_ms: int = 0) -> int:
    value = value.strip()
    zone = local_timezone()
    now = datetime.now(zone)
    try:
        relative = _RELATIVE.fullmatch(value)
        if relative:
            return _ms(_after(now, _relative_minutes(relative)))
        units = re.fullmatch(r"\+?(\d+)\s*([mh])", value.lower())
        if units:
            return _ms(_after(now, int(units[1]) * (60 if units[2] == "h" else 1)))
        absolute = re.fullmatch(r"(\d{4}-\d{2}-\d{2})[ T](.+)", value)
        if absolute:
            base = datetime.strptime(absolute[1], "%Y-%m-%d").replace(tzinfo=zone)
            value = absolute[2]
        else:
            base = datetime.fromtimestamp(base_due_ms / 1000, zone) if base_due_ms else None
        period = next((word for word in _PERIODS if value.startswith(word)), "")
        clock = _CLOCK.fullmatch(value[len(period) :].strip())
        if clock:
            return _ms(_at_time(now, base, *_clock_time(clock, period)))
    except (ValueError, OverflowError, OSError) as exc:
        raise InputError(f"提醒时间超出范围: {value}") from exc
    raise InputError(
        f"无法解析提醒时间: {value}", "支持 HH:MM、YYYY-MM-DD HH:MM、下午三点半、30分钟后或 +2h"
    )
