"""Plan changes first; submit approved groups with per-task readback and history."""

from __future__ import annotations

import argparse
import json
import sys
from contextlib import ExitStack
from datetime import datetime
from pathlib import Path

from .changes import Change, create, nonblank, parse_content, positive, remove, update
from .client import ApiError, AuthError
from .credentials import CredentialError
from .domain import (
    TodoService,
    day_range,
    find_task,
    fmt_date,
    fmt_time,
    is_active,
    is_deleted,
    local_timezone,
    parse_due,
    parse_remind,
    short_id,
)
from .errors import (
    ConflictError,
    DomainError,
    InputError,
    MutationRejectedError,
    WriteVerificationError,
)
from .state_store import PrivateStore


def write_flags(parser, *, planned=True):
    parser.add_argument("--dry-run", action="store_true", help="仅生成计划，不提交或保存")
    parser.add_argument("--yes", "-y", action="store_true", help="明确确认本次操作")
    if planned:
        parser.add_argument("--plan-id", type=nonblank, help="校验本次预览的账号、范围、版本和字段")
    parser.set_defaults(func=run)


def group_option(parser):
    parser.add_argument(
        "--batch-size",
        type=int,
        choices=range(1, 6),
        help="计划模式每次提交的最大条数（默认 5，1 为逐条）",
    )


def version_guard(parser):
    parser.add_argument("--expect-version", type=int, help="仅在单条任务当前版本与预览一致时提交")


DUPLICATE_HELP = "拒绝同名同日待办；新增已完成任务时也检查已完成记录"


def options(parser, *, adding):
    parser.add_argument("--describe")
    parser.add_argument("--difficulty", type=int, choices=range(6))
    for name in ("due", "remind", "cat"):
        group = parser.add_mutually_exclusive_group()
        group.add_argument("--" + name)
        if not adding:
            group.add_argument("--clear-" + name, action="store_true")
    if adding:
        parser.add_argument("--sublist")
        parser.add_argument("--no-parse", action="store_true")
        parser.add_argument("--complete", action="store_true", help="创建时标记为已完成")
        parser.add_argument("--check-duplicate", action="store_true", help=DUPLICATE_HELP)
    else:
        parser.add_argument("--content", type=nonblank)
        group = parser.add_mutually_exclusive_group()
        group.add_argument("--shift-reminder", action="store_true", help="提醒随计划日期移动")
        group.add_argument("--keep-reminder", action="store_true", help="保留原提醒时间")


def add_write_commands(sub):
    p = sub.add_parser("add", help="新增任务")
    p.add_argument("content", type=nonblank)
    p.add_argument("--bind-account", action="store_true", help="预览时加载账号以生成计划 ID")
    options(p, adding=True)
    write_flags(p)
    p = sub.add_parser("import", help="从 JSON 数组批量录入")
    p.add_argument("file", help="文件名或 -（标准输入）")
    p.add_argument("--bind-account", action="store_true", help="预览时加载账号以生成计划 ID")
    group_option(p)
    p.add_argument("--check-duplicate", action="store_true", help=DUPLICATE_HELP)
    write_flags(p)
    for name, label in [
        ("done", "标记完成"),
        ("undo", "取消完成"),
        ("rm", "软删除"),
        ("postpone", "延期"),
        ("update", "更新字段"),
    ]:
        p = sub.add_parser(name, help=label)
        if name == "update":
            p.add_argument("task_id", type=nonblank)
            options(p, adding=False)
        else:
            p.add_argument("task_id", nargs="*" if name == "postpone" else "+", type=nonblank)
        if name in ("done", "undo", "postpone"):
            group_option(p)
        version_guard(p)
        if name == "rm":
            p.add_argument("--force", "-f", action="store_true", help="仅精确 ID 可跳过确认")
        if name == "postpone":
            p.add_argument("--overdue", action="store_true", help="全部过期待办")
            g = p.add_mutually_exclusive_group()
            g.add_argument("--days", type=positive, help="从各自原日期推迟 N 天")
            g.add_argument("--to", help="目标日期，如 tomorrow 或 next-monday")
        write_flags(p)
    p = sub.add_parser("sub", help="管理子任务（从 1 开始编号）")
    actions = p.add_subparsers(dest="action", required=True)
    for action in ("list", "add", "done", "undo", "rename", "rm", "move"):
        q = actions.add_parser(action)
        q.add_argument("task_id", type=nonblank)
        if action not in ("list", "add"):
            q.add_argument("index", type=positive)
        if action in ("add", "rename"):
            q.add_argument("title", type=nonblank)
        if action == "move":
            q.add_argument("to", type=positive)
        if action == "list":
            q.add_argument("--offline", action="store_true", help="只读已授权的本地快照")
            q.set_defaults(func=run)
        else:
            version_guard(q)
            write_flags(q)


def read_tasks(service, args):
    if (
        getattr(args, "plan_id", None)
        and args.cmd not in ("rm", "pending")
        and not getattr(args, "overdue", False)
    ):
        # Guard cached inputs with both the live version and the reviewed plan digest.
        return service.snapshot_fetch()
    return (
        service.snapshot_full(persist=False)
        if getattr(args, "dry_run", False)
        else service.snapshot_full()
    )


def add_fields(service, item, preview):
    from .cli import get_service, resolve_category

    if service is None and item.cat is not None:
        service = get_service()
    fields = parse_content(item.content, item.due, item.remind, item.no_parse)
    fields["complete"] = getattr(item, "complete", False)
    fields["standbyInt1"] = resolve_category(service, item.cat, writing=True, persist=not preview)
    for key, value in [
        ("taskDescribe", item.describe),
        ("standbyStr2", item.sublist),
        ("snowAssess", item.difficulty),
    ]:
        if value is not None:
            fields[key] = value
    if item.sublist:
        from .task_ops import sub_items

        sub_items(fields)
    return fields


def import_rows(path):
    try:
        raw = sys.stdin.read() if path == "-" else Path(path).read_text(encoding="utf-8")
        rows = json.loads(raw)
    except (OSError, ValueError) as exc:
        raise InputError(f"不能读取任务数组: {exc}") from exc
    if not isinstance(rows, list) or not rows:
        raise InputError("导入文件必须是非空 JSON 数组")
    defaults = dict.fromkeys(("due", "remind", "cat", "describe", "sublist", "difficulty"))
    defaults.update(no_parse=False, complete=False)
    allowed = defaults.keys() | {"content"}
    for index, row in enumerate(rows, 1):
        if isinstance(row, str):
            row = {"content": row}
        if not isinstance(row, dict) or "content" not in row or row.keys() - allowed:
            raise InputError(f"第 {index} 项缺少 content 或含未知字段")
        item = argparse.Namespace(**{**defaults, **row})
        if type(item.complete) is not bool:
            raise InputError(f"第 {index} 项 complete 必须为布尔值")
        if (
            type(item.no_parse) is not bool
            or (
                item.difficulty is not None
                and (type(item.difficulty) is not int or item.difficulty not in range(6))
            )
            or any(
                v is not None and not isinstance(v, str)
                for k, v in row.items()
                if k not in ("difficulty", "no_parse", "complete")
            )
        ):
            raise InputError(f"第 {index} 项字段类型或重要程度有误")
        yield item


def identity(t):
    return ((t.get("taskContent") or "").strip().casefold(), t.get("todoTime") or 0)


def additions(args, service):
    from .cli import gen_task_id

    preview = getattr(args, "dry_run", False)
    items = import_rows(args.file) if args.cmd == "import" else [args]
    plans = []
    check = getattr(args, "check_duplicate", False)
    existing = read_tasks(service, args) if check else []
    seen = {identity(t) for t in existing if is_active(t)}
    completed = {identity(t) for t in existing if t.get("complete") and not is_deleted(t)}
    for item in items:
        fields = add_fields(service, item, preview)
        key = identity(fields)
        if check and (key in seen or (fields["complete"] and key in completed)):
            raise ConflictError(f"检测到同名同日任务：{fields['taskContent']}")
        seen.add(key)
        uid = service.credentials.user_id if service else 0
        task_id = f"preview-{len(plans) + 1}" if preview else gen_task_id(uid)
        plans.append(create(task_id, uid, fields))
    return plans


def update_fields(args, service, task):
    from .cli import resolve_category
    from .task_ops import postpone_fields

    changes = {
        k: v
        for k, v in [
            ("taskContent", args.content),
            ("taskDescribe", args.describe),
            ("snowAssess", args.difficulty),
        ]
        if v is not None
    }
    if args.cat is not None or args.clear_cat:
        changes["standbyInt1"] = resolve_category(
            service, args.cat, writing=True, persist=not args.dry_run
        )
    explicit = args.remind is not None or args.clear_remind
    if (args.shift_reminder or args.keep_reminder) and (
        explicit or (args.due is None and not args.clear_due)
    ):
        raise InputError("提醒保留或平移选项只能与修改日期一起使用，不能同时指定新提醒")
    if args.shift_reminder:
        if args.clear_due or not task.get("todoTime"):
            raise InputError("平移提醒需要原日期和目标日期")
        changes.update(
            postpone_fields(task, fmt_date(parse_due(args.due)), datetime.now(local_timezone()))
        )
    elif args.due is not None or args.clear_due:
        changes["todoTime"] = 0 if args.clear_due else parse_due(args.due)
        if (
            task.get("reminderTime")
            and changes["todoTime"] != task.get("todoTime")
            and not explicit
            and not args.keep_reminder
        ):
            raise InputError(
                "任务已有提醒，请明确选择 --keep-reminder、--shift-reminder、--remind 或 --clear-remind"
            )
    if explicit:
        changes["reminderTime"] = (
            0
            if args.clear_remind
            else parse_remind(args.remind, changes.get("todoTime", task.get("todoTime", 0)))
        )
    if not changes and not args.shift_reminder:
        raise InputError("没有要更新的字段")
    return changes


def targets(args, tasks, now):
    ids = args.task_id if isinstance(args.task_id, list) else [args.task_id]
    when = None
    if args.cmd == "postpone":
        if args.days is None and args.to is None:
            if not ids:
                raise InputError("请指定延期天数或目标日期")
            when, ids = ids[-1], ids[:-1]
        else:
            when = f"+{args.days}" if args.days else args.to
        if args.overdue:
            if ids:
                raise InputError("--overdue 和具体任务不可同时使用")
            start, _ = day_range(now)
            from .task_ops import postpone_fields

            postpone_fields({}, when, now)  # Validate the date even for an empty selection.
            overdue = []
            for t in tasks:
                if not is_active(t):
                    continue
                due = t.get("todoTime")
                if due is None:
                    continue
                if type(due) is not int or due < 0:
                    raise InputError("计划日期格式异常，未执行批量延期")
                if 0 < due < start:
                    overdue.append(t)
            return overdue, when
    if not ids:
        raise InputError("请指定任务")
    selected = [find_task(tasks, query) for query in ids]
    if len({t["taskId"] for t in selected}) != len(selected):
        raise InputError("多个条件选中了同一任务，请去重")
    deleting = args.cmd == "rm" or (args.cmd == "sub" and args.action == "rm")
    unattended = getattr(args, "force", False) or getattr(args, "yes", False) or len(ids) > 1
    if (
        deleting
        and unattended
        and any(
            q not in (t["taskId"], short_id(t["taskId"]))
            for q, t in zip(ids, selected, strict=False)
        )
    ):
        raise InputError("跳过确认或批量删除必须使用完整 ID 或六位短码")
    return selected, when


def build_changes(args, service, tasks):
    from .task_ops import edit_subtasks, postpone_fields

    now = datetime.now(local_timezone())
    selected, when = targets(args, tasks, now)
    expected = getattr(args, "expect_version", None)
    if expected is not None:
        if len(selected) != 1 or getattr(args, "overdue", False):
            raise InputError("--expect-version 仅适用于指定的一条任务")
        if (
            expected < 0
            or type(selected[0].get("version")) is not int
            or selected[0].get("version") != expected
        ):
            raise ConflictError("任务版本与预览不符，请重新查看后再操作")
    plans = []
    for t in selected:
        if args.cmd == "rm":
            plans.append(remove(t))
        elif args.cmd in ("done", "undo"):
            done = args.cmd == "done"
            plans.append(update(t, {"complete": done}, "完成" if done else "取消完成"))
        elif args.cmd == "update":
            plans.append(update(t, update_fields(args, service, t)))
        elif args.cmd == "postpone":
            plans.append(update(t, postpone_fields(t, when, now), "延期"))
        elif args.cmd == "sub":
            raw = edit_subtasks(
                t,
                args.action,
                index=getattr(args, "index", None),
                title=getattr(args, "title", None),
                to=getattr(args, "to", None),
            )
            plans.append(update(t, {"standbyStr2": raw}, "更新子任务"))
    return plans


def duplicate(change, task):
    return (
        not is_deleted(task)
        and (change.task.get("complete") or is_active(task))
        and identity(task) == identity(change.task)
    )


def verify_current(change, tasks):
    if change.source_id:
        for live in tasks:
            if is_deleted(live):
                continue
            if live["taskId"] == change.source_id or (
                live.get("taskContent") == change.task["taskContent"]
                and (live.get("todoTime") or 0) == change.task["todoTime"]
            ):
                raise ConflictError("原任务已恢复或出现同名同日任务，停止重建")
    if change.before is not None:
        current = next((t for t in tasks if t["taskId"] == change.id), None)
        if current != change.before:
            raise ConflictError(f"任务已变化，停止提交：{change.id}")


def can_revert(change, observed, version, warnings):
    """Matching the intended effect is weaker than proving a full record safe to undo."""
    from .recovery import _fields

    if observed is None:
        return change.task["status"] == "delete"
    if version is None or observed.get("version") != version:
        warnings.append("回读版本与确认版本不一致，禁止自动撤回本次操作")
        return False
    try:
        if _fields(change.task) == _fields(observed):
            return True
    except InputError:
        pass
    warnings.append("回读时存在计划外的字段差异，禁止自动撤回本次操作")
    return False


def commit_one(service, store, change, before_send, on_ack):
    operation = (
        store.record(change.before, change.task, change.action, verified=False) if store else None
    )
    observed = None

    def verify(tasks):
        nonlocal observed
        observed = next((t for t in tasks if t.get("taskId") == change.id), None)
        return change.verify(tasks)

    before_send(operation)
    if isinstance(service, TodoService):
        outcome = service.mutate(change.task, verify, on_ack=on_ack)
    else:
        # Compatibility with providers implementing the original two-argument interface.
        outcome = service.mutate(change.task, verify)
    warnings = [outcome.warning] if outcome.warning else []
    if store:
        after = observed or dict(change.task, version=outcome.version)
        reversible = outcome.verified and can_revert(change, observed, outcome.version, warnings)
        try:
            store.finalize(operation, after, verified=reversible)
        except (DomainError, OSError) as exc:
            warnings.append(f"云端已提交，但本地历史未能更新：{exc}")
    return dict(
        change.summary(),
        status="verified" if outcome.verified else "unverified",
        committed=True,
        verified=outcome.verified,
        version=outcome.version,
        recovered_from_ambiguous=outcome.recovered_from_ambiguous,
        operation_id=operation,
        warnings=warnings,
    )


def _category_names(service, plans, *, refresh=False):
    """Only bind explicitly assigned categories, not unrelated categories in the account."""
    from .cli import _categories

    ids = {p.expected["standbyInt1"] for p in plans if p.expected.get("standbyInt1")}
    if not ids:
        return {}
    categories = _categories(service, refresh=refresh, persist=False)
    names = {}
    for category_id in ids:
        category = categories.get(category_id)
        if not category or category.get("delete") or category.get("deleting"):
            raise ConflictError("目标分类已不存在，请重新预览")
        names[category_id] = category["categoryName"]
    return names


def recheck_categories(args, service, group):
    # Category edits need not advance the task version. Reuse one lookup per group.
    current = _category_names(service, group, refresh=True)
    if any(args.category_names.get(key) != name for key, name in current.items()):
        raise ConflictError("目标分类已更名，请重新预览")


def execute(args, service, plans: list[Change], *, require_confirm=False, batch=None):
    from .cli import confirm, emit, get_history

    if len({p.id for p in plans}) != len(plans):
        raise InputError("计划中存在重复任务 ID")
    digest = None
    if batch is None and hasattr(args, "plan_id"):
        from .plan import check

        args.category_names = _category_names(service, plans)
        digest = check(service, plans, args)
    results = [
        dict(
            p.summary(),
            status="pending" if p.expected else "unchanged",
            committed=False,
            verified=False,
        )
        for p in plans
    ]
    preview = getattr(args, "dry_run", False)
    lines = [p.describe() if p.expected else f"{p.id} 无需变更" for p in plans]
    count = sum(bool(p.expected) for p in plans)
    if preview and not digest and service is None and args.cmd in ("import", "add"):
        lines.append("免凭证预览未绑定账号；需要计划 ID 时请加 --bind-account 重新预览。")
    if preview and digest:
        for key, name in sorted(args.category_names.items()):
            lines.append(f"目标分类：{key}  {name}")
        lines.append(f"计划 ID：{digest}（使用此计划时每组最多 {args.batch_size} 条）")
    if preview or not count:
        for r in results:
            if r["status"] == "pending":
                r["status"] = "preview"
        emit(
            args,
            {
                "dry_run": preview,
                **(
                    {
                        "plan_id": digest,
                        "batch_size": args.batch_size,
                        "category_names": args.category_names,
                    }
                    if digest
                    else {}
                ),
                "affected": count,
                "results": results,
                "committed": False,
                "verified": False,
            },
            "\n".join((["仅预览，未提交"] if preview else []) + lines + [f"涉及 {count} 条变更"]),
        )
        return
    needs_confirmation = require_confirm or len(plans) > 1 or getattr(args, "overdue", False)
    prompted = needs_confirmation and not (
        getattr(args, "yes", False) or getattr(args, "force", False)
    )
    if prompted:
        if getattr(args, "json", False) or getattr(args, "file", None) == "-":
            raise InputError("需要明确确认，请先 --dry-run 查看计划，再用 --yes 提交")
        print("\n".join(lines))
        if not confirm(f"确认提交 {count} 条变更？"):
            print("已取消。")
            return
    if prompted and digest:
        recheck_categories(args, service, plans)
    store = get_history(service)
    if prompted and len(plans) > 1 and any(p.before is not None for p in plans):
        # Do not persist a plan that already became stale during the user prompt.
        latest = service.snapshot_full()
        try:
            for p in plans:
                verify_current(p, latest)
        except ConflictError as exc:
            print(str(exc))
            raise SystemExit(1) from exc
    with ExitStack() as stack:
        if store and not batch:
            stack.enter_context(PrivateStore(store.root).lock("submission"))
        return _submit(args, service, plans, results, store, batch, stack)


def _submit(args, service, plans, results, store, batch, stack):
    from .cli import error_info
    from .pending import start

    tracked = store is not None and (
        len(plans) > 1 or args.cmd == "import" or getattr(args, "overdue", False)
    )
    if batch is None and tracked:
        batch = start(stack, service, store, plans, args.cmd)
    if batch and not batch.checks and getattr(args, "plan_id", None) and args.batch_size > 1:
        from .bulk import submit_groups

        failure, warnings, text = submit_groups(args, service, store, batch, plans, results)
        return _report(args, results, batch, failure, warnings, text)
    failed = None
    warnings = []
    text = []
    for index, change in enumerate(plans):
        row = results[index]
        if not change.expected:
            text.append(f"{change.id} 无需变更")
            continue
        if failed:
            row["status"] = "skipped"
            if batch:
                try:
                    batch.mark(index, "skipped")
                except (DomainError, OSError):
                    warnings.append("未能标记跳过项，未提交这些任务")
            text.append(f"{change.id} 未执行")
            continue
        sent = False
        try:
            if index and getattr(args, "plan_id", None) and args.cmd == "import":
                recheck_categories(args, service, [change])
            if batch and batch.checks:
                batch.recheck(service, index)
                # Preserve every approved absolute date and ID, but refresh the edit timestamp.
                if change.before is not None:
                    from dataclasses import replace
                    from time import time_ns

                    change = replace(
                        change, task=dict(change.task, updateTime=time_ns() // 1_000_000)
                    )
            elif change.source_id or change.before is not None:
                # Recheck each target, including the first non-interactive item.
                destructive = args.cmd in ("restore", "revert", "rm") or (
                    args.cmd == "sub" and args.action == "rm"
                )
                latest = service.snapshot_full() if destructive else service.snapshot_fetch()
                verify_current(change, latest)
            elif getattr(args, "check_duplicate", False) and any(
                duplicate(change, t) for t in service.snapshot_fetch()
            ):
                raise ConflictError("提交前出现同名同日任务，停止新增")

            def before_send(operation, current=batch, position=index, entry=row):
                nonlocal sent
                if current:
                    current.mark(position, "in_flight", operation)
                entry["operation_id"] = operation
                sent = True

            def on_ack(version, current=batch, position=index, entry=row):
                entry.update(committed=True, version=version, status="unverified")
                if current:
                    current.mark_many(
                        [(position, "in_flight", entry["operation_id"])],
                        versions={position: version},
                    )

            results[index] = row = commit_one(service, store, change, before_send, on_ack)
        except (ApiError, CredentialError, DomainError, OSError, KeyboardInterrupt) as exc:
            failed = error_info(exc)
            if isinstance(exc, WriteVerificationError):
                row.update(status="mismatch", committed=True)
            elif row["committed"] is not True:
                unknown = (
                    sent
                    and not getattr(exc, "push_not_sent", False)
                    and not isinstance(exc, (AuthError, MutationRejectedError))
                )
                row.update(
                    status="unknown" if unknown else "failed", committed=None if unknown else False
                )
            row["error"] = failed
            if batch:
                try:
                    batch.mark(index, row["status"])
                except (DomainError, OSError):
                    warnings.append("无法记录该条结果；核对前禁止重发")
            text.append(f"{change.id} {failed['message']}")
            if failed.get("hint"):
                text.append(failed["hint"])
            continue
        if batch:
            try:
                batch.mark(index, row["status"], row["operation_id"])
            except (OSError, DomainError):
                failed = {
                    "code": "journal_error",
                    "message": "云端已提交，但无法更新批次日志。请先核对",
                }
                row["warnings"].append(failed["message"])
        warnings.extend(row["warnings"])
        text.append(f"✔ 云端已{change.action}  {change.id}  {row['title']}")
        for key, fmt, name in [("todoTime", fmt_date, "日期"), ("reminderTime", fmt_time, "提醒")]:
            if change.expected.get(key):
                text.append(f"  {name}: {fmt(change.expected[key])}")
        if row["operation_id"]:
            text.append(f"  操作 ID: {row['operation_id']}")
        if row["verified"]:
            text.append(
                "  状态: "
                + (
                    "响应丢失，已通过远端状态核验"
                    if row["recovered_from_ambiguous"]
                    else "云端已提交并核验"
                )
            )
        else:
            text.append("  状态: 云端已提交，状态核验待后续刷新")
            if any(p.expected for p in plans[index + 1 :]):
                failed = {
                    "code": "verification_pending",
                    "message": "为避免重复操作，剩余任务未执行",
                }
    return _report(args, results, batch, failed, warnings, text)


def _report(args, results, batch, failed, warnings, text):
    from .cli import emit

    data = {
        "ok": not failed,
        "skipped_count": sum(r["status"] == "skipped" for r in results),
        "unknown_count": sum(r["committed"] is None for r in results),
        "pending_verification_count": sum(r["status"] == "unverified" for r in results),
        "mismatch_count": sum(r["status"] == "mismatch" for r in results),
        "failed_count": sum(r["status"] == "failed" for r in results),
        "dry_run": False,
        "results": results,
        "warnings": warnings,
        "committed_count": sum(r["committed"] is True for r in results),
        "verified_count": sum(r["verified"] for r in results),
    }
    if batch:
        data["batch_id"] = batch.batch_id
        text.insert(0, f"批次：{batch.batch_id}")
        if batch.checks:
            data["reconciliation"] = batch.checks
            if any(r.get("history_status") == "manual_check" for r in batch.checks):
                warnings.append("部分历史记录版本不确定，禁止自动撤回")
            data["blocked"] = sum(r["status"] in ("conflict", "blocked") for r in batch.checks)
            if data["blocked"]:
                warnings.append(f"另有 {data['blocked']} 条冲突或结果未知，未提交，请人工核对")
    if len(results) == 1:
        data.update(results[0])
        data["warnings"] = warnings
    if failed:
        data["error"] = failed
    emit(args, data, "\n".join(text))
    if failed:
        raise SystemExit(130 if failed["code"] == "interrupted" else 1)


def run(args):
    from .cli import emit, get_service

    if getattr(args, "plan_id", None) and args.dry_run:
        raise InputError("预览时不要指定 --plan-id")
    if getattr(args, "batch_size", None) is not None and not (args.dry_run or args.plan_id):
        raise InputError("请先按相同 --batch-size 预览，再使用 --plan-id 提交")
    args.batch_size = (args.batch_size or 5) if hasattr(args, "batch_size") else 1
    if args.cmd in ("add", "import"):
        # A plain preview can be used on a machine with no configured account.
        local = getattr(args, "dry_run", False) and not getattr(args, "check_duplicate", False)
        service = None if local and not getattr(args, "bind_account", False) else get_service()
        plans = additions(args, service)
        if service is None and any(p.task.get("standbyInt1") for p in plans):
            service = get_service()
            # An offline import may first encounter a category halfway through the file.
            for change in plans:
                change.task["userId"] = service.credentials.user_id
        return execute(args, service, plans, require_confirm=args.cmd == "import")
    service = get_service()
    if args.cmd == "sub" and args.action == "list":
        from .task_ops import sub_items

        task = find_task(service.snapshot_fetch(), args.task_id)
        items = sub_items(task)
        text = "\n".join(f"{i['index']}. [{'x' if i['done'] else ' '}] {i['title']}" for i in items)
        return emit(
            args,
            {"task_id": task["taskId"], "items": items, "total": len(items)},
            text or "(无子任务)",
        )
    plans = build_changes(args, service, read_tasks(service, args))
    execute(
        args,
        service,
        plans,
        require_confirm=args.cmd == "rm" or (args.cmd == "sub" and args.action == "rm"),
    )
