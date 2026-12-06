"""命令行界面。所有用户输出和退出码都集中在这里。"""

from __future__ import annotations

import argparse
import json
import plistlib
import shlex
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import NoReturn
from xml.parsers.expat import ExpatError

from .client import ApiError, AuthError, TransportError
from .credentials import CredentialError, load_credentials
from .domain import (
    AmbiguousTaskError,
    DomainError,
    MutationOutcome,
    TodoService,
    _parse_chinese_datetime,
    _parse_sublist,
    _sublist_progress,
    day_range,
    find_task,
    fmt_date,
    fmt_time,
    gen_task_id,
    is_active,
    local_timezone,
    parse_due,
    parse_remind,
    render_table,
    short_id,
)


_SERVICE: TodoService | None = None
_CATEGORY_CACHE: dict[int, dict] | None = None


def die(message: str, hint: str | None = None, code: int = 1) -> NoReturn:
    sys.stderr.write(f"✗ {message}\n")
    if hint:
        sys.stderr.write(f"  💡 {hint}\n")
    raise SystemExit(code)


def get_service() -> TodoService:
    global _SERVICE
    if _SERVICE is None:
        _SERVICE = TodoService(load_credentials())
    return _SERVICE


def _categories(service: TodoService) -> dict[int, dict]:
    global _CATEGORY_CACHE
    if _CATEGORY_CACHE is None:
        try:
            _CATEGORY_CACHE = service.categories()
        except ApiError as exc:
            sys.stderr.write(f"  ⚠ 分类读取失败，列表将不显示分类名: {exc}\n")
            _CATEGORY_CACHE = {}
    return _CATEGORY_CACHE


def resolve_category(service: TodoService, name_or_id: str | None) -> int:
    if not name_or_id:
        return 0
    if name_or_id.isdigit():
        return int(name_or_id)
    for category_id, category in _categories(service).items():
        if category.get("categoryName") == name_or_id:
            return category_id
    raise DomainError(f"未找到分类: {name_or_id}", "用 todo cats 查看可选分类")


def _render(service: TodoService, tasks: list[dict], **kwargs) -> str:
    return render_table(tasks, categories=_categories(service), **kwargs)


def _print_mutation_outcome(outcome: MutationOutcome) -> None:
    if outcome.recovered_from_ambiguous:
        print("  状态: 请求响应无法确认，已通过远端状态核验确认成功")
    elif outcome.verified:
        print("  状态: 云端已提交并核验")
    else:
        print("  状态: 云端已提交，状态核验待后续刷新")
    if outcome.warning:
        sys.stderr.write(f"  ⚠ {outcome.warning}\n")


def _version_label(outcome: MutationOutcome) -> str:
    return f"v{outcome.version}" if outcome.version is not None else "version unknown"


def _matches_fields(tasks: list[dict], task_id: str, expected: dict[str, object]) -> bool:
    remote = next((task for task in tasks if task.get("taskId") == task_id), None)
    return remote is not None and all(
        _matches_field(key, remote.get(key), value) for key, value in expected.items()
    )


def _matches_field(key: str, actual: object, expected: object) -> bool:
    if key == "snowAssess":
        return type(actual) is int and actual == expected
    if actual == expected:
        return True
    if key in ("taskDescribe", "standbyStr2") and expected == "" and actual is None:
        return True
    if key == "standbyStr2" and isinstance(actual, str) and isinstance(expected, str):
        expected_items = _parse_sublist(expected, collapse_whitespace=False)
        return (
            bool(expected_items)
            and _parse_sublist(actual, collapse_whitespace=False) == expected_items
        )
    return False


def confirm(prompt: str) -> bool:
    try:
        answer = input(f"{prompt} [y/N] ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        return False
    return answer in ("y", "yes")


def cmd_list(args) -> None:
    service = get_service()
    tasks = service.snapshot_full() if args.refresh else service.snapshot_fetch()
    pool = [task for task in tasks if is_active(task)] if not args.all else [
        task for task in tasks if not task.get("delete")
    ]
    pool.sort(key=lambda task: task.get("createTime") or 0, reverse=True)
    if args.limit:
        pool = pool[:args.limit]
    print(_render(service, pool, show_id=not args.no_id, show_subtasks=args.subtasks))
    print(f"\n— 共 {len(pool)} 条 —")


def cmd_today(args) -> None:
    today_start, today_end = day_range(datetime.now(local_timezone()))
    service = get_service()
    tasks = service.snapshot_fetch()
    today_pool = [
        task for task in tasks
        if not task.get("delete") and today_start <= task.get("todoTime", 0) < today_end
    ]
    today_pool.sort(key=lambda task: (task.get("complete") or False, task.get("taskSort", 0)))
    if args.strict:
        print(_render(service, today_pool, show_id=not args.no_id, show_subtasks=args.subtasks))
        pending = sum(1 for task in today_pool if not task.get("complete"))
        completed = sum(1 for task in today_pool if task.get("complete"))
        print(f"\n— 今天 {pending} 待办 / {completed} 完成 —")
        return

    overdue = [
        task for task in tasks
        if not task.get("delete")
        and not task.get("complete")
        and 0 < (task.get("todoTime") or 0) < today_start
    ]
    overdue.sort(key=lambda task: task.get("todoTime") or 0)
    if overdue:
        print(f"⏳ 拖延中（{len(overdue)} 条）")
        print(_render(service, overdue, show_id=not args.no_id, show_subtasks=args.subtasks))
        print()
    print("📅 今天")
    print(_render(service, today_pool, show_id=not args.no_id, show_subtasks=args.subtasks))
    pending = sum(1 for task in today_pool if not task.get("complete"))
    completed = sum(1 for task in today_pool if task.get("complete"))
    print(f"\n— 今天 {pending} 待办 / {completed} 完成；拖延 {len(overdue)} 条 —")


def cmd_overdue(args) -> None:
    now = datetime.now(local_timezone())
    today_start, _ = day_range(now)
    service = get_service()
    tasks = service.snapshot_fetch()
    pool = [
        task for task in tasks
        if not task.get("delete")
        and not task.get("complete")
        and 0 < (task.get("todoTime") or 0) < today_start
    ]
    pool.sort(key=lambda task: task.get("todoTime") or 0)
    if args.limit:
        pool = pool[:args.limit]
    if not pool:
        print("(没有拖延任务)")
        return

    category_map = _categories(service)
    rows: list[str] = []
    for task in pool:
        due_date = datetime.fromtimestamp(task["todoTime"] / 1000, now.tzinfo).date()
        days = (now.date() - due_date).days
        identifier = short_id(task["taskId"]) if not args.no_id else ""
        prefix = f"{identifier}  " if identifier else ""
        metadata: list[str] = []
        category_id = task.get("standbyInt1") or 0
        if category_id and category_id in category_map:
            metadata.append(f"[{category_map[category_id]['categoryName']}]")
        progress = _sublist_progress(task.get("standbyStr2"))
        if progress:
            metadata.append(progress)
        content = (task.get("taskContent") or "").replace("\n", " ").strip()
        parts = [f"{prefix}· {fmt_date(task.get('todoTime', 0))}"]
        if metadata:
            parts.append(" ".join(metadata))
        parts.append(content)
        rows.append("  ".join(parts) + f"  ⏳ {days} 天")
        if args.subtasks:
            for completed, title in _parse_sublist(task.get("standbyStr2")):
                rows.append(f"    - [{'x' if completed else ' '}] {title}")
    print("\n".join(rows))
    print(f"\n— 拖延 {len(pool)} 条 —")


def cmd_search(args) -> None:
    service = get_service()
    keyword = args.keyword.lower()
    hits = [
        task for task in service.snapshot_fetch()
        if not task.get("delete")
        and (
            keyword in (task.get("taskContent") or "").lower()
            or keyword in (task.get("taskDescribe") or "").lower()
        )
    ]
    hits.sort(key=lambda task: -(task.get("updateTime") or 0))
    if args.limit:
        hits = hits[:args.limit]
    print(_render(service, hits, show_id=True, show_subtasks=args.subtasks))
    print(f"\n— 命中 {len(hits)} 条 —")


def cmd_show(args) -> None:
    task = find_task(get_service().snapshot_fetch(), args.task_id)
    print(json.dumps(task, ensure_ascii=False, indent=2))


def cmd_whoami(_args) -> None:
    credentials = get_service().credentials
    print(f"userId   : {credentials.user_id}")
    print(f"userName : {credentials.user_name}")
    print(f"token    : {credentials.token[:8]}…{credentials.token[-4:]}  (来源: {credentials.source})")


def _installed_app_version() -> str | None:
    for applications in (Path("/Applications"), Path.home() / "Applications"):
        info_path = applications / "Todo清单.app" / "Contents" / "Info.plist"
        try:
            with info_path.open("rb") as stream:
                info = plistlib.load(stream)
        except (OSError, ValueError, ExpatError):
            continue
        if isinstance(info, dict):
            version = info.get("CFBundleShortVersionString") or info.get("CFBundleVersion")
            if isinstance(version, str) and version:
                return version
    return None


def cmd_doctor(_args) -> None:
    print(f"macOS 应用版本: {_installed_app_version() or '未检测到'}")
    try:
        service = get_service()
    except CredentialError:
        print("凭证来源: 未能加载")
        raise
    credentials = service.credentials
    print(f"凭证来源: {credentials.source}")
    if credentials.file_mtime is not None:
        modified = datetime.fromtimestamp(credentials.file_mtime).astimezone()
        print(f"凭证文件更新时间: {modified:%Y-%m-%d %H:%M:%S %z}")

    try:
        server_version = service.client.get_current_version()
    except AuthError:
        die("云端鉴权失败，现有凭证已失效", "更新当前来源的凭证后，再运行 todo doctor")
    except TransportError:
        die("云端连接失败，暂时无法确认凭证", "检查网络后，再运行 todo doctor")
    except ApiError:
        die("云端接口返回异常，暂时无法确认凭证")
    print(f"云端鉴权: 通过（任务同步版本 {server_version}）")


def cmd_export_creds(_args) -> None:
    credentials = get_service().credentials
    print(f"export TODO_CLI_USER_ID={credentials.user_id}")
    print(f"export TODO_CLI_TOKEN={shlex.quote(credentials.token)}")
    if credentials.user_name:
        print(f"export TODO_CLI_USER_NAME={shlex.quote(credentials.user_name)}")


def cmd_review(args) -> None:
    now = datetime.now(local_timezone())
    today_start = now.replace(hour=0, minute=0, second=0, microsecond=0, fold=0)
    service = get_service()
    tasks = service.snapshot_full()
    if args.month:
        period_start = today_start.replace(day=1)
        period_label = f"本月 ({period_start.strftime('%Y-%m')})"
    else:
        period_start = today_start - timedelta(days=now.weekday())
        end_label = (period_start + timedelta(days=6)).strftime("%m-%d")
        period_label = f"本周 ({period_start.strftime('%Y-%m-%d')} ~ {end_label})"

    period_start_ms = int(period_start.timestamp() * 1000)
    today_start_ms = int(today_start.timestamp() * 1000)
    long_ago_ms = int((today_start - timedelta(days=14)).timestamp() * 1000)
    active = [task for task in tasks if not task.get("delete")]
    completed = [
        task for task in active
        if task.get("complete") and (task.get("syncTime") or 0) >= period_start_ms
    ]
    added = [task for task in active if (task.get("createTime") or 0) >= period_start_ms]
    long_pending = [
        task for task in active
        if not task.get("complete") and (task.get("createTime") or 0) < long_ago_ms
    ]
    long_pending.sort(key=lambda task: task.get("createTime") or 0)
    inbox = [
        task for task in active
        if not task.get("complete") and not task.get("standbyInt1") and not task.get("todoTime")
    ]
    overdue = [
        task for task in active
        if not task.get("complete") and 0 < (task.get("todoTime") or 0) < today_start_ms
    ]
    rate = (len(completed) / len(added) * 100) if added else 0.0
    print(f"📊 {period_label} 回顾")
    print(f"  完成 {len(completed)} ✔   新增 {len(added)} +   完成率 {rate:.0f}%")
    print()
    if overdue:
        print(f"⏰ 已过期未完成 {len(overdue)} 条  → todo overdue 看清单")
    if inbox:
        print(f"📥 收件箱积压 {len(inbox)} 条（无分类无日期）  → todo inbox 看清单")
    if long_pending:
        print("\n🚨 挂太久了（>14 天未完成，按起始时间）")
        category_map = _categories(service)
        for task in long_pending[:args.long_limit]:
            created = datetime.fromtimestamp((task.get("createTime") or 0) / 1000, now.tzinfo)
            days = (now.date() - created.date()).days
            category_id = task.get("standbyInt1") or 0
            category = (
                f"[{category_map[category_id]['categoryName']}] "
                if category_id and category_id in category_map else ""
            )
            content = (task.get("taskContent") or "").replace("\n", " ").strip()
            print(f"  • {short_id(task['taskId'])}  {category}{content}  ({days} 天前)")
        if len(long_pending) > args.long_limit:
            print(f"  ... 还有 {len(long_pending) - args.long_limit} 条")


def cmd_inbox(args) -> None:
    service = get_service()
    pool = [
        task for task in service.snapshot_fetch()
        if not task.get("delete")
        and not task.get("complete")
        and not task.get("standbyInt1")
        and not task.get("todoTime")
    ]
    pool.sort(key=lambda task: task.get("createTime") or 0, reverse=True)
    if args.limit:
        pool = pool[:args.limit]
    print(_render(service, pool, show_id=not args.no_id, show_subtasks=args.subtasks))
    print(f"\n— 收件箱 {len(pool)} 条（无分类无日期，建议处理或归类） —")


def cmd_categories(_args) -> None:
    for category_id, category in sorted(
        _categories(get_service()).items(),
        key=lambda item: item[1].get("listSort", 0),
    ):
        print(f"{category_id:>8}  {category['categoryName']:<10}  {category.get('categoryColor', '')}")


def cmd_add(args) -> None:
    service = get_service()
    content = args.content
    todo_time = parse_due(args.due) if args.due else 0
    reminder_time = parse_remind(args.remind, todo_time) if args.remind else 0
    if not args.no_parse and not args.due and not args.remind:
        cleaned, automatic_due, automatic_reminder = _parse_chinese_datetime(
            content, datetime.now(local_timezone()),
        )
        if (automatic_due or automatic_reminder) and cleaned:
            content = cleaned
            todo_time = automatic_due
            reminder_time = automatic_reminder
    category_id = resolve_category(service, args.cat)
    now = int(time.time() * 1000)
    task = {
        "taskId": gen_task_id(service.credentials.user_id),
        "userId": service.credentials.user_id,
        "taskContent": content,
        "taskDescribe": args.describe or "",
        "status": "add",
        "complete": False,
        "delete": False,
        "version": 0,
        "createTime": now,
        "updateTime": now,
        "syncTime": 0,
        "todoTime": todo_time,
        "reminderTime": reminder_time,
        "taskSort": 100.0,
        "standbyInt1": category_id,
        "snowAdd": 0,
        "snowAssess": args.difficulty if args.difficulty is not None else 0,
        "standbyStr1": None,
        "standbyStr2": args.sublist,
        "standbyStr3": None,
        "standbyStr4": None,
    }
    expected = {
        "taskContent": content,
        "todoTime": todo_time,
        "reminderTime": reminder_time,
        "standbyInt1": category_id,
        "delete": False,
    }
    for key, supplied in (
        ("taskDescribe", args.describe),
        ("snowAssess", args.difficulty),
        ("standbyStr2", args.sublist),
    ):
        if supplied is not None:
            expected[key] = supplied
    outcome = service.mutate(task, lambda tasks: _matches_fields(tasks, task["taskId"], expected))
    print(f"✔ 云端已新增  {_version_label(outcome)}  {task['taskId']}")
    print(f"  内容: {content}")
    if todo_time:
        print(f"  日期: {fmt_date(todo_time)}")
    if reminder_time:
        print(f"  提醒: {fmt_time(reminder_time)}")
    if category_id:
        print(f"  分类: {_categories(service).get(category_id, {}).get('categoryName', category_id)}")
    _print_mutation_outcome(outcome)


def _toggle_complete(task_id: str, target: bool, verb: str) -> None:
    service = get_service()
    task = dict(find_task(service.snapshot_full(), task_id))
    if task.get("complete") == target:
        print(f"已经是「{verb}」状态，无需变更：{task.get('taskContent')}")
        return
    task["complete"] = target
    task["status"] = "update"
    task["updateTime"] = int(time.time() * 1000)
    outcome = service.mutate(
        task,
        lambda tasks: _matches_fields(tasks, task["taskId"], {"complete": target}),
    )
    print(f"✔ 云端已{verb}  {_version_label(outcome)}  {task['taskContent']}")
    _print_mutation_outcome(outcome)


def cmd_done(args) -> None:
    _toggle_complete(args.task_id, True, "完成")


def cmd_undo(args) -> None:
    _toggle_complete(args.task_id, False, "取消完成")


def cmd_update(args) -> None:
    service = get_service()
    task = dict(find_task(service.snapshot_full(), args.task_id))
    changed: list[str] = []
    expected: dict[str, object] = {}
    if args.content is not None:
        task["taskContent"] = args.content
        expected["taskContent"] = args.content
        changed.append("content")
    if args.describe is not None:
        task["taskDescribe"] = args.describe
        expected["taskDescribe"] = args.describe
        changed.append("describe")
    if args.due is not None:
        task["todoTime"] = parse_due(args.due)
        expected["todoTime"] = task["todoTime"]
        changed.append("due")
    if args.clear_due:
        task["todoTime"] = 0
        expected["todoTime"] = 0
        changed.append("due(cleared)")
    if args.remind is not None:
        task["reminderTime"] = parse_remind(args.remind, task.get("todoTime", 0))
        expected["reminderTime"] = task["reminderTime"]
        changed.append("remind")
    if args.clear_remind:
        task["reminderTime"] = 0
        expected["reminderTime"] = 0
        changed.append("remind(cleared)")
    if args.cat is not None:
        task["standbyInt1"] = resolve_category(service, args.cat)
        expected["standbyInt1"] = task["standbyInt1"]
        changed.append("category")
    if not changed:
        raise DomainError(
            "没有要更新的字段",
            "可用 --content/--describe/--due/--remind/--cat/--clear-due/--clear-remind",
        )
    task["status"] = "update"
    task["updateTime"] = int(time.time() * 1000)
    outcome = service.mutate(
        task,
        lambda tasks: _matches_fields(tasks, task["taskId"], expected),
    )
    print(f"✔ 云端已更新 [{', '.join(changed)}]  {_version_label(outcome)}  {task['taskContent']}")
    _print_mutation_outcome(outcome)


def cmd_rm(args) -> None:
    service = get_service()
    task = dict(find_task(service.snapshot_full(), args.task_id))
    if not args.force:
        print(f"将软删除任务：{task.get('taskContent')}  ({task['taskId']})")
        if not confirm("确认?"):
            print("已取消。")
            return
    task["delete"] = True
    task["deleting"] = True
    task["status"] = "delete"
    task["updateTime"] = int(time.time() * 1000)

    def deleted(tasks: list[dict]) -> bool:
        remote = next((item for item in tasks if item.get("taskId") == task["taskId"]), None)
        return remote is None or remote.get("delete") is True

    outcome = service.mutate(task, deleted)
    print(f"✔ 云端已删除  {_version_label(outcome)}  {task['taskContent']}")
    _print_mutation_outcome(outcome)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="todo", description="Todo清单 CLI（云直连）")
    sub = parser.add_subparsers(dest="cmd", required=True)

    command = sub.add_parser("list", help="列出任务")
    command.add_argument("--all", action="store_true", help="包含已完成")
    command.add_argument("--limit", type=int, default=50)
    command.add_argument("--refresh", action="store_true", help="强制全量同步")
    command.add_argument("--no-id", action="store_true", help="隐藏短 taskId 列")
    command.add_argument("--subtasks", action="store_true", help="展开显示子任务")
    command.set_defaults(func=cmd_list)

    command = sub.add_parser("today", help="今日任务（默认含拖延）")
    command.add_argument("--no-id", action="store_true")
    command.add_argument("--strict", action="store_true", help="严格只显示今天，不含拖延")
    command.add_argument("--subtasks", action="store_true", help="展开显示子任务")
    command.set_defaults(func=cmd_today)

    command = sub.add_parser("overdue", help="列出拖延未完成")
    command.add_argument("--no-id", action="store_true")
    command.add_argument("--limit", type=int, default=50)
    command.add_argument("--subtasks", action="store_true", help="展开显示子任务")
    command.set_defaults(func=cmd_overdue)

    command = sub.add_parser("search", help="按关键词搜索")
    command.add_argument("keyword")
    command.add_argument("--limit", type=int, default=20)
    command.add_argument("--subtasks", action="store_true")
    command.set_defaults(func=cmd_search)

    command = sub.add_parser("show", help="按 taskId 或唯一关键词查看完整字段")
    command.add_argument("task_id")
    command.set_defaults(func=cmd_show)

    command = sub.add_parser("whoami", help="显示当前账号")
    command.set_defaults(func=cmd_whoami)
    command = sub.add_parser("doctor", help="检查应用版本、凭证来源和云端鉴权")
    command.set_defaults(func=cmd_doctor)
    command = sub.add_parser("export-creds", help="打印跨机部署用的 shell export 语句")
    command.set_defaults(func=cmd_export_creds)
    command = sub.add_parser("cats", help="列出分类")
    command.set_defaults(func=cmd_categories)

    command = sub.add_parser("review", help="周/月回顾（GTD 风格）")
    command.add_argument("--month", action="store_true")
    command.add_argument("--long-limit", type=int, default=10)
    command.set_defaults(func=cmd_review)

    command = sub.add_parser("inbox", help="收件箱：未分类无日期的任务")
    command.add_argument("--no-id", action="store_true")
    command.add_argument("--limit", type=int, default=50)
    command.add_argument("--subtasks", action="store_true")
    command.set_defaults(func=cmd_inbox)

    command = sub.add_parser("add", help="新增任务")
    command.add_argument("content")
    command.add_argument("--describe")
    command.add_argument("--due")
    command.add_argument("--remind")
    command.add_argument("--cat")
    command.add_argument("--difficulty", type=int, choices=range(6))
    command.add_argument("--sublist")
    command.add_argument("--no-parse", action="store_true")
    command.set_defaults(func=cmd_add)

    command = sub.add_parser("done", help="标记完成")
    command.add_argument("task_id")
    command.set_defaults(func=cmd_done)
    command = sub.add_parser("undo", help="取消完成")
    command.add_argument("task_id")
    command.set_defaults(func=cmd_undo)

    command = sub.add_parser("update", help="修改任务字段")
    command.add_argument("task_id")
    command.add_argument("--content")
    command.add_argument("--describe")
    command.add_argument("--due")
    command.add_argument("--clear-due", action="store_true")
    command.add_argument("--remind")
    command.add_argument("--clear-remind", action="store_true")
    command.add_argument("--cat")
    command.set_defaults(func=cmd_update)

    command = sub.add_parser("rm", help="软删除")
    command.add_argument("task_id")
    command.add_argument("--force", "-f", action="store_true")
    command.set_defaults(func=cmd_rm)
    return parser


def main(argv: list[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    args.func(args)


def entrypoint(argv: list[str] | None = None) -> None:
    try:
        main(argv)
    except AmbiguousTaskError as exc:
        print(f"匹配多条 ({len(exc.candidates)})，请使用更精确的 taskId 或关键词:")
        for task in exc.candidates[:10]:
            mark = "✔" if task.get("complete") else "·"
            print(f"  {task.get('taskId', '')}  {mark} {task.get('taskContent', '')}")
        raise SystemExit(1) from exc
    except (CredentialError, ApiError, DomainError) as exc:
        die(str(exc), getattr(exc, "hint", None))
    except KeyboardInterrupt:
        sys.stderr.write("\n中断。\n")
        raise SystemExit(130)


__all__ = [
    "entrypoint", "main", "build_parser", "render_table",
    "_parse_chinese_datetime", "_parse_sublist", "_sublist_progress",
]
