"""Conservative recovery: restore editable fields, never replace the entire account."""

from __future__ import annotations

from .changes import EDITABLE, create, nonblank, positive, remove, update
from .domain import find_task, fmt_time, gen_task_id, is_deleted, short_id
from .errors import ConflictError, InputError
from .writes import execute, read_tasks, write_flags


def add_recovery_commands(sub):
    p = sub.add_parser("history", help="查看本机操作历史")
    p.add_argument("task_id", nargs="?", type=nonblank, help="完整 ID 或短码，含已删除任务")
    p.add_argument("--limit", type=positive, default=20)
    p.set_defaults(func=run)
    p = sub.add_parser("backup", help="保存完整任务快照，或 list 列出本机备份")
    p.add_argument("action", choices=("create", "list"), nargs="?", default="create")
    p.add_argument("--dry-run", action="store_true")
    p.set_defaults(func=run)
    for name, label in [
        ("diff", "对比备份与云端"),
        ("restore", "从备份恢复任务"),
        ("revert", "撤回一条已核验操作"),
    ]:
        p = sub.add_parser(name, help=label)
        p.add_argument("identifier", type=nonblank)
        if name != "revert":
            p.add_argument("--task", type=nonblank, help="只选择一条备份任务")
        if name == "restore":
            p.add_argument(
                "--expect-version", type=int, help="覆盖指定任务前核对当前版本，必须搭配 --task"
            )
        if name != "diff":
            write_flags(p, planned=False)
        p.set_defaults(func=run)


def _fields(task):
    defaults = {
        "taskDescribe": "",
        "standbyStr2": "",
        "complete": False,
        "todoTime": 0,
        "reminderTime": 0,
        "snowAssess": 0,
        "standbyInt1": 0,
    }
    fields = {k: task.get(k) if task.get(k) is not None else defaults.get(k) for k in EDITABLE}
    nonblank(fields["taskContent"])
    if not all(isinstance(fields[k], str) for k in ("taskDescribe", "standbyStr2")):
        raise InputError("备份中的任务描述或子任务格式异常")
    for k in ("todoTime", "reminderTime", "standbyInt1", "snowAssess"):
        if type(fields[k]) is not int or fields[k] < 0:
            raise InputError(f"备份字段不合法：{k}")
    if fields["snowAssess"] > 5:
        raise InputError("备份重要程度超出 0～5 范围")
    for key in ("todoTime", "reminderTime"):
        try:
            fmt_time(fields[key])
        except (OverflowError, ValueError, OSError) as exc:
            raise InputError("备份日期超出可用范围") from exc
    if fields["complete"] not in (False, True):
        raise InputError("备份中的完成状态无效")
    fields["complete"] = bool(fields["complete"])
    return fields


def _copy(task, current, service):
    fields = _fields(task)
    if any(
        t.get("taskContent") == fields["taskContent"]
        and (t.get("todoTime") or 0) == fields["todoTime"]
        for t in current.values()
    ):
        raise ConflictError("已有同名同日任务，停止重建以防重复")
    uid = service.credentials.user_id
    return create(gen_task_id(uid), uid, fields, "重建副本", source_id=task["taskId"])


def _guard(current, expected):
    if (
        not current
        or type(expected) is not int
        or expected < 0
        or type(current.get("version")) is not int
        or current.get("version") != expected
    ):
        raise ConflictError("当前任务不存在或版本不符，拒绝覆盖。请重新查看任务和差异")


def _revert(entry, current, service):
    if not entry["verified"]:
        raise ConflictError("原操作未经核验，拒绝自动撤回")
    before, after = entry["before"], entry["after"]
    live = current.get(after["taskId"])
    if after.get("delete"):
        if live or not before:
            raise ConflictError("原任务仍存在或缺少旧记录，不能重建")
        return _copy(before, current, service)
    _guard(live, after.get("version"))
    if _fields(live) != _fields(after):
        raise ConflictError("任务内容已变化，拒绝撤回")
    if before is None:
        return remove(live)
    prior, saved = _fields(before), _fields(after)
    return update(live, {k: v for k, v in prior.items() if saved[k] != v}, "撤回修改")


def _backup_plan(args, saved, current, service):
    if args.task:
        saved = [find_task(saved, args.task)]
    expected = getattr(args, "expect_version", None)
    if expected is not None and not args.task:
        raise InputError("--expect-version 必须搭配 --task")
    rows, plans = [], []
    for task in saved:
        if is_deleted(task):
            continue
        key = task["taskId"]
        live = current.get(key)
        if expected is not None:
            _guard(live, expected)
        old, new = _fields(task), _fields(live) if live else {}
        diff = {
            k: {"backup": value, "current": new.get(k)}
            for k, value in old.items()
            if new.get(k) != value
        }
        if not diff:
            continue
        rows.append(
            {
                "task_id": key,
                "title": old["taskContent"],
                "state": "changed" if live else "missing",
                "current_version": live.get("version") if live else None,
                "fields": diff,
            }
        )
        if args.cmd == "diff":
            continue
        if live:
            if expected is None:
                raise ConflictError(
                    f"任务 {key} 已发生变化。请用 diff 查看，指定 --task 和 --expect-version 单独恢复"
                )
            plans.append(update(live, {k: old[k] for k in diff}, "恢复字段"))
        else:
            plans.append(_copy(task, current, service))
            current[plans[-1].id] = plans[-1].task
    if args.cmd == "diff" and not args.task:
        known = {t["taskId"] for t in saved if not is_deleted(t)}
        rows.extend(
            {
                "task_id": key,
                "title": t.get("taskContent"),
                "state": "only_remote",
                "current_version": t.get("version"),
                "fields": {},
            }
            for key, t in current.items()
            if key not in known
        )
    return rows, plans


def run(args):
    from .cli import emit, get_history, get_service

    service = get_service()
    store = get_history(service)
    if args.cmd == "history":
        if args.task_id and len(args.task_id) == 6:
            entries = [
                r
                for r in store.list_entries(limit=2**63 - 1)
                if short_id(r["after"]["taskId"]) == args.task_id
            ]
            if len({r["after"]["taskId"] for r in entries}) > 1:
                raise InputError("该短码对应多个历史任务，请用完整 ID")
            entries = entries[: args.limit]
        else:
            entries = store.list_entries(args.limit, args.task_id)
        text = "\n".join(
            f"{e['id']}  {fmt_time(e['created_at'])}  {e['action']}  {'已核验' if e['verified'] else '未核验'}  {e['after']['taskId']}  {e['after'].get('taskContent', '')}"
            for e in entries
        )
        return emit(args, {"entries": entries, "returned": len(entries)}, text or "(无操作历史)")
    if args.cmd == "backup":
        if args.action == "list":
            backups = store.list_backups()
            text = "\n".join(
                f"{b['id']}  {fmt_time(b['created_at'])}  {b['count']} 条" for b in backups
            )
            return emit(args, {"backups": backups, "total": len(backups)}, text or "(无备份)")
        tasks = read_tasks(service, args)
        identifier = None if args.dry_run else store.backup(tasks)
        return emit(
            args,
            {"backup_id": identifier, "total": len(tasks), "dry_run": args.dry_run},
            f"{'仅预览，未保存' if args.dry_run else '已备份 ' + identifier}  {len(tasks)} 条",
        )
    entry = store.get(args.identifier) if args.cmd == "revert" else None
    saved = None if entry else store.load_backup(args.identifier)
    current = {t["taskId"]: t for t in read_tasks(service, args) if not is_deleted(t)}
    if entry:
        plans = [_revert(entry, current, service)]
    else:
        rows, plans = _backup_plan(args, saved, current, service)
        if args.cmd == "diff":
            text = "\n".join(
                f"{r['state']}  {r['task_id']}  v{r['current_version']}  {r['title']}  {', '.join(r['fields'])}"
                for r in rows
            )
            return emit(
                args, {"differences": rows, "total": len(rows)}, text or "(可恢复字段无差异)"
            )
    execute(args, service, plans, require_confirm=True)
