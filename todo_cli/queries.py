"""Read-only task queries and local network diagnostics."""

from __future__ import annotations

import argparse
import json
from datetime import datetime, timedelta

from . import network
from .client import ApiError
from .domain import (
    DomainError,
    InputError,
    _parse_sublist,
    day_range,
    find_task,
    is_deleted,
    local_timezone,
    parse_due,
    render_table,
    short_id,
)

# Default limits preserve the old views. Zero means no truncation.
_VIEWS = {
    "list": ("列出任务（默认未完成）", 50),
    "today": ("今日任务（默认含拖延）", 0),
    "tomorrow": ("明日任务", 0),
    "week": ("本周任务（周一至周日）", 0),
    "month": ("本月任务", 0),
    "agenda": ("从今天开始的日程", 0),
    "overdue": ("列出拖延未完成", 50),
    "search": ("搜索标题、描述和子任务", 20),
    "inbox": ("收件箱：未分类无日期的任务", 50),
}


def _nonnegative(value: str) -> int:
    number = int(value)
    if number < 0:
        raise argparse.ArgumentTypeError("不能为负数")
    return number


def _positive(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("天数必须大于 0")
    return number


def add_read_commands(sub) -> None:
    def register(name, help_text):
        command = sub.add_parser(name, help=help_text)
        mode = command.add_mutually_exclusive_group()
        mode.add_argument("--refresh", action="store_true", help="强制刷新")
        mode.add_argument("--offline", action="store_true", help="只读已授权的本机快照，不联网")
        command.set_defaults(func=run)
        return command

    for name, (description, limit) in _VIEWS.items():
        command = register(name, description)
        command.add_argument("--limit", type=_nonnegative, default=limit, help="最多显示条数，0 不限")
        command.add_argument("--no-id", action="store_true", help="隐藏短 taskId 列")
        command.add_argument("--subtasks", action="store_true", help="展开显示子任务")
        command.add_argument("--difficulty", type=int, choices=range(6), help="重要程度")
        command.add_argument("--has-reminder", action="store_true", help="只看有提醒的任务")
        command.add_argument(
            "--sort",
            choices=("due", "created", "updated", "difficulty"),
            help="按计划日期升序，或按创建、更新、重要程度降序",
        )
        if name != "inbox":
            command.add_argument("--cat", help="分类名或 ID，0 表示未分类")
            command.add_argument("--from", dest="date_from", help="计划日期起点（含当天）")
            command.add_argument("--to", dest="date_to", help="计划日期终点（含当天）")
        if name == "overdue":
            command.set_defaults(pending=True, completed=False)
        else:
            state = command.add_mutually_exclusive_group()
            state.add_argument("--all", action="store_true", help="包含已完成")
            state.add_argument("--completed", action="store_true", help="只看已完成")
            state.add_argument("--pending", action="store_true", help="只看未完成")
        if name in ("list", "search"):
            dates = command.add_mutually_exclusive_group()
            dates.add_argument("--no-date", action="store_true", help="只看无日期的任务")
            dates.add_argument("--week", action="store_true", help="只看本周")
            dates.add_argument("--month", action="store_true", help="只看本月")
        if name == "search":
            command.add_argument("keyword")
        elif name == "today":
            command.add_argument("--strict", action="store_true", help="严格只显示今天，不含拖延")
        elif name == "week":
            command.add_argument("--next", action="store_true", help="改看下周")
        elif name == "agenda":
            command.add_argument("--days", type=_positive, default=7, help="天数（含今天，默认 7）")

    register("show", "按 taskId 或唯一关键词查看完整字段").add_argument("task_id")
    register("cats", "列出分类")
    stats = sub.add_parser("stats", help="查看本机累计统计")
    stats.add_argument("--network", required=True, action="store_true", help="离线查看网络和缓存统计")
    stats.add_argument("--offline", action="store_true", default=True, help="仅访问本机（默认）")
    stats.set_defaults(func=_network_stats)
    review = register("review", "周/月回顾")
    period = review.add_mutually_exclusive_group()
    period.add_argument("--week", action="store_true", help="本周（默认）")
    period.add_argument("--month", action="store_true", help="本月")
    review.add_argument("--long-limit", type=_nonnegative, default=10, help="长期未完成任务展示条数")


def _window(args, today: datetime) -> tuple[int | None, int | None]:
    """Intersect the view with explicit dates, using an exclusive local midnight end."""
    if args.cmd == "inbox":
        return None, None
    if getattr(args, "no_date", False) and (args.date_from or args.date_to):
        raise InputError("--no-date 不能和 --from 或 --to 同时使用")
    try:
        lower = parse_due(args.date_from) if args.date_from is not None else None
        upper = parse_due(args.date_to) if args.date_to is not None else None
        if upper is not None:
            if lower is not None and lower > upper:
                raise InputError("--from 不能晚于 --to")
            upper = day_range(datetime.fromtimestamp(upper / 1000, today.tzinfo))[1]

        start = end = None
        if args.cmd == "today":
            start = today if args.strict else None
            end = today + timedelta(days=1)
        elif args.cmd == "overdue":
            end = today
        elif args.cmd == "tomorrow":
            start, end = today + timedelta(days=1), today + timedelta(days=2)
        elif args.cmd == "week" or getattr(args, "week", False):
            start = today - timedelta(days=today.weekday())
            if getattr(args, "next", False):
                start += timedelta(days=7)
            end = start + timedelta(days=7)
        elif args.cmd == "month" or getattr(args, "month", False):
            start = today.replace(day=1)
            end = (start + timedelta(days=31)).replace(day=1)
        elif args.cmd == "agenda":
            start, end = today, today + timedelta(days=args.days)
    except (OverflowError, OSError) as exc:
        raise InputError("日期或天数超出范围") from exc
    if start is not None:
        first = int(start.timestamp() * 1000)
        lower = first if lower is None else max(lower, first)
    if end is not None:
        stop = int(end.timestamp() * 1000)
        upper = stop if upper is None else min(upper, stop)
    return lower, upper


def _contains(task: dict, keyword: str) -> bool:
    return (
        keyword in (task.get("taskContent") or "").casefold()
        or keyword in (task.get("taskDescribe") or "").casefold()
        or any(keyword in title.casefold() for _, title in _parse_sublist(task.get("standbyStr2")))
    )


def _select(args, tasks, bounds, category_id, midnight):
    lower, upper = bounds
    keyword = args.keyword.casefold() if args.cmd == "search" else None
    pending = args.pending or (args.cmd in ("list", "inbox") and not args.all and not args.completed)
    pool = []
    for task in tasks:
        due = task.get("todoTime") or 0
        done = bool(task.get("complete"))
        if is_deleted(task) or (pending and done):
            continue
        if not done and args.completed:
            continue
        if args.cmd == "today" and done and due < midnight:
            continue  # Past completions are not overdue.
        if args.cmd == "inbox" and (due or task.get("standbyInt1")):
            continue
        if getattr(args, "no_date", False) and due:
            continue
        if (lower is not None or upper is not None) and due <= 0:
            continue
        if lower is not None and due < lower:
            continue
        if upper is not None and due >= upper:
            continue
        if category_id is not None and (task.get("standbyInt1") or 0) != category_id:
            continue
        if args.difficulty is not None and (task.get("snowAssess") or 0) != args.difficulty:
            continue
        if args.has_reminder and (task.get("reminderTime") or 0) <= 0:
            continue
        if keyword is not None and not _contains(task, keyword):
            continue
        pool.append(task)

    order = args.sort or {"list": "created", "inbox": "created", "search": "updated"}.get(
        args.cmd, "due"
    )
    if args.cmd == "today" and not args.sort:
        pool.sort(
            key=lambda t: (
                (t["todoTime"],)
                if t["todoTime"] < midnight
                else (midnight, bool(t.get("complete")), t.get("taskSort") or 0)
            )
        )
    elif order == "due":
        pool.sort(
            key=lambda t: (
                not t.get("todoTime"),
                t.get("todoTime") or 0,
                bool(t.get("complete")),
                t.get("taskSort") or 0,
            )
        )
    else:
        field = {"created": "createTime", "updated": "updateTime", "difficulty": "snowAssess"}[order]
        pool.sort(key=lambda t: t.get(field) or 0, reverse=True)
        if args.cmd == "today" and not args.strict:
            pool.sort(key=lambda t: t["todoTime"] >= midnight)  # Keep overdue section first.
    return pool


def _days_since(now, timestamp):
    return (now.date() - datetime.fromtimestamp(timestamp / 1000, now.tzinfo).date()).days


def _view_text(args, data, now, categories):
    def table(rows):
        return render_table(
            rows, show_id=not args.no_id, show_subtasks=args.subtasks, categories=categories
        )

    rows = data["tasks"]
    total, count = data["total"], data["returned"]
    limited = f"，显示 {count} 条" if count < total else ""
    if args.cmd == "today":
        late = data["overdue"]
        sections = []
        if late:
            sections.append(f"⏳ 拖延中（{late} 条）\n{table(rows[:late])}")
        if not late or count > late or count == total:
            heading = "" if args.strict else "📅 今天\n"
            sections.append(heading + table(rows[late:]))
        summary = f"今天 {data['pending']} 待办 / {data['completed']} 完成"
        if not args.strict:
            summary += f"；拖延 {late} 条"
        sections.append(f"— {summary}{limited} —")
        return "\n\n".join(sections)
    if args.cmd == "overdue":
        if not rows:
            return "(没有拖延任务)"
        lines = []
        for task in rows:
            # Preserve the old overdue suffix before any expanded subtasks.
            first, *children = table([{**task, "reminderTime": 0}]).splitlines()
            lines.append(f"{first}  ⏳ {_days_since(now, task['todoTime'])} 天")
            lines.extend(children)
        return "\n".join(lines) + f"\n\n— 拖延 {total} 条{limited} —"
    label = {
        "list": "共",
        "search": "命中",
        "inbox": "收件箱",
        "tomorrow": "明天",
        "month": "本月",
        "agenda": "日程",
        "week": "下周" if getattr(args, "next", False) else "本周",
    }
    note = "（无分类无日期，建议处理或归类）" if args.cmd == "inbox" else ""
    return f"{table(rows)}\n\n— {label[args.cmd]} {total} 条{limited}{note} —"


def _review(args, tasks, now, today, categories_for):
    if args.month:
        start = today.replace(day=1)
        label = f"本月 ({start:%Y-%m})"
    else:
        start = today - timedelta(days=today.weekday())
        label = f"本周 ({start:%Y-%m-%d} ~ {start + timedelta(days=6):%m-%d})"
    since, until = int(start.timestamp() * 1000), int(now.timestamp() * 1000)
    midnight = int(today.timestamp() * 1000)
    cutoff = int((today - timedelta(days=14)).timestamp() * 1000)
    added = completed = added_done = overdue = inbox = 0
    long_pending = []
    for task in tasks:
        if is_deleted(task):
            continue
        created = task.get("createTime") or 0
        if since <= created <= until:
            added += 1
            added_done += int(bool(task.get("complete")))
        if task.get("complete"):
            # Legacy snapshots expose syncTime, not necessarily a completion event.
            finished = task.get("completeTime") or task.get("syncTime") or task.get("updateTime") or 0
            completed += int(since <= finished <= until)
            continue
        due = task.get("todoTime") or 0
        overdue += int(0 < due < midnight)
        inbox += int(not due and not task.get("standbyInt1"))
        if 0 < created < cutoff:
            long_pending.append(task)
    long_pending.sort(key=lambda t: t["createTime"])
    rows = long_pending[: args.long_limit]
    rate = 100 * added_done / added if added else 0.0
    data = {
        "period": "month" if args.month else "week",
        "start": start.date().isoformat(),
        "added": added,
        "completed": completed,
        "added_completed": added_done,
        "completion_rate": rate,
        "overdue": overdue,
        "inbox": inbox,
        "long_pending": len(long_pending),
        "tasks": rows,
        "total": len(long_pending),
        "returned": len(rows),
    }
    if args.json:
        return data, ""
    rate_text = f"{rate:.0f}% ({added_done}/{added})" if added else "—（无新增）"
    lines = [
        f"📊 {label} 回顾",
        f"  完成 {completed} ✔   新增 {added} +   新增任务完成率 {rate_text}",
        "",
    ]
    if overdue:
        lines.append(f"⏰ 已过期未完成 {overdue} 条  → todo overdue 看清单")
    if inbox:
        lines.append(f"📥 收件箱积压 {inbox} 条（无分类无日期）  → todo inbox 看清单")
    if long_pending:
        lines.append("\n🚨 挂太久了（>14 天未完成，按起始时间）")
        categories = categories_for(rows)
        for task in rows:
            category = categories.get(task.get("standbyInt1"))
            prefix = f"[{category['categoryName']}] " if category else ""
            content = (task.get("taskContent") or "").replace("\n", " ").strip()
            days = _days_since(now, task["createTime"])
            lines.append(f"  • {short_id(task['taskId'])}  {prefix}{content}  ({days} 天前)")
        if len(rows) < len(long_pending):
            lines.append(f"  ... 还有 {len(long_pending) - len(rows)} 条")
    return data, "\n".join(lines)


def cooldown_text(stats):
    seconds = stats["cooldown_remaining"]
    return f"本机限流冷却：剩余 {seconds} 秒" if seconds else "本机限流冷却：无已知等待时间"


def _network_stats(args):
    from .cli import emit

    stats = network.snapshot()
    lines = [
        f"本机累计请求 {stats['requests']} 次（{stats['request_ms']} ms），限流 {stats['rate_limited']} 次",
        f"重试等待 {stats['waits']} 次（{stats['wait_ms']} ms）",
        cooldown_text(stats),
    ]
    for kind, label in (("tasks", "任务"), ("categories", "分类")):
        cache = stats["cache"][kind]
        total = cache["hits"] + cache["misses"]
        rate = f"{cache['hit_rate']:.1%}（{cache['hits']}/{total}）" if total else "暂无样本"
        lines.append(f"{label}缓存命中率：{rate}")
    if stats["events"]:
        lines.append("最近限流记录：")
        for event in reversed(stats["events"]):
            stamp = (
                datetime.fromtimestamp(event["time"] / 1000).astimezone().isoformat(timespec="seconds")
            )
            delay = event["retry_after"]
            wait = f"建议等待 {delay} 秒" if delay is not None else "等待时间未知"
            lines.append(f"  {stamp}  {event['endpoint']}  {wait}")
    emit(args, {"offline": True, "network": stats}, "\n".join(lines))


def run(args) -> None:
    from .cli import _categories, emit, get_service, resolve_category
    from .cli import datetime as clock

    if args.cmd == "search" and not args.keyword.strip():
        raise InputError("搜索词不能为空")
    if args.cmd == "show" and not args.task_id.strip():
        raise InputError("任务 ID 或关键词不能为空")
    service = get_service()
    if args.cmd == "cats":
        categories = _categories(service, refresh=args.refresh)
        pairs = sorted(categories.items(), key=lambda item: item[1].get("listSort") or 0)
        text = "\n".join(
            f"{key:>8}  {cat['categoryName']:<10}  {cat.get('categoryColor', '')}" for key, cat in pairs
        )
        emit(
            args,
            {"categories": [cat for _, cat in pairs], "total": len(pairs), "returned": len(pairs)},
            text,
        )
        return
    if args.cmd == "show":
        tasks = service.snapshot_full() if args.refresh else service.snapshot_fetch()
        task = find_task(tasks, args.task_id)
        emit(args, {"task": task}, json.dumps(task, ensure_ascii=False, indent=2))
        return

    now = clock.now(local_timezone())
    today = now.replace(hour=0, minute=0, second=0, microsecond=0, fold=0)
    bounds = _window(args, today) if args.cmd != "review" else None
    cat = getattr(args, "cat", None)
    named = bool(cat and not cat.strip().isdecimal())
    if named and args.refresh:
        _categories(service, refresh=True)
    category_id = resolve_category(service, cat) if cat is not None else None
    warnings = []

    def categories_for(rows):
        # Resolve all displayed IDs together, including both sections of today.
        ids = {task["standbyInt1"] for task in rows if task.get("standbyInt1")}
        if not ids:
            return {}
        try:
            categories = _categories(service, refresh=args.refresh and not named)
            if not args.refresh and not ids.issubset(categories):
                categories = _categories(service, refresh=True)
        except (ApiError, DomainError, OSError):
            if cat is not None:
                raise
            warnings.append("分类读取失败，已省略分类名。")
            return {}
        if not ids.issubset(categories):
            warnings.append("刷新后仍有未知分类，已省略相应分类名。")
        return categories

    tasks = service.snapshot_full() if args.refresh else service.snapshot_fetch()
    if args.cmd == "review":
        data, text = _review(args, tasks, now, today, categories_for)
    else:
        midnight = int(today.timestamp() * 1000)
        pool = _select(args, tasks, bounds, category_id, midnight)
        rows = pool[: args.limit] if args.limit else pool
        data = {"tasks": rows, "total": len(pool), "returned": len(rows)}
        if args.cmd == "today":
            late = sum(task["todoTime"] < midnight for task in pool)
            done = sum(bool(task.get("complete")) for task in pool)
            data.update(overdue=late, completed=done, pending=len(pool) - late - done)
        text = "" if args.json else _view_text(args, data, now, categories_for(rows))
    if warnings:
        data["warnings"] = warnings
    emit(args, data, text)
