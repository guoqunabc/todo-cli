"""Recover a frozen batch only after reconciling remote state and approving the exact plan."""

from __future__ import annotations

import hashlib
import json
from contextlib import ExitStack

from .batch_journal import BatchJournal
from .changes import nonblank
from .errors import ConflictError, InputError
from .state_store import PrivateStore


def journal_for(service, history):
    return BatchJournal(service.credentials, service.client.api_base, PrivateStore(history.root))


class TrackedBatch:
    """The caller holds the per-batch lock, including the entire submission loop."""

    def __init__(self, journal, batch_id, indices, checks=None):
        self.journal = journal
        self.batch_id = batch_id
        self.indices = indices
        self.checks = checks

    def recheck(self, service, position):
        # Re-evaluate the entire approval scope, not just the next task.
        latest = service.snapshot_full(persist=False)
        rows = self.journal.reconcile(self.batch_id, latest)
        _check_categories(service, self.journal.plans(self.batch_id), rows)
        expected = self.indices[position:]
        ready = [r["index"] for r in rows if r["status"] == "ready"]
        if ready != expected or any(
            rows[i].get("category_name") != self.checks[i].get("category_name") for i in expected
        ):
            for i in expected:
                if (
                    rows[i].get("category_name") != self.checks[i].get("category_name")
                    and rows[i]["status"] == "ready"
                ):
                    rows[i].update(status="conflict", reason="分类已变化")
            self.checks = rows
            raise ConflictError("提交前可执行范围已变化，停止恢复，请重新预览")

    def mark_many(self, changes, *, versions=None):
        self.journal.mark_many(
            self.batch_id,
            [(self.indices[i], status, op) for i, status, op in changes],
            versions={self.indices[i]: v for i, v in (versions or {}).items()},
        )

    def mark(self, index, status, operation_id=None):
        self.journal.mark(self.batch_id, self.indices[index], status, operation_id=operation_id)


def start(stack: ExitStack, service, history, plans, command):
    journal = journal_for(service, history)
    batch_id = journal.create(plans, command)
    stack.enter_context(journal.lock(batch_id))
    if any(i["status"] not in ("pending", "unchanged") for i in journal.load(batch_id)["items"]):
        raise ConflictError("批次已被其他进程处理，请重新核对")
    return TrackedBatch(journal, batch_id, list(range(len(plans))))


def add_pending_commands(sub):
    p = sub.add_parser("pending", help="检查中断批次，核对后只继续未提交的变更")
    p.set_defaults(func=run, action="list")
    actions = p.add_subparsers(dest="operation")
    for name, label in [
        ("list", "列出待核对批次"),
        ("inspect", "查看本地计划"),
        ("reconcile", "只读查询云端，核对执行结果"),
        ("resume", "预览或继续指定批次"),
    ]:
        a = actions.add_parser(name, help=label)
        a.set_defaults(action=name)
        if name != "list":
            a.add_argument("batch_id", type=nonblank)
        if name in ("reconcile", "resume"):
            g = a.add_mutually_exclusive_group()
            g.add_argument("--dry-run", action="store_true", help="不记录核对结果，不写云端")
            g.add_argument("--yes", action="store_true", help="确认核对或按已预览范围继续")
        if name == "resume":
            a.add_argument("--plan-id", help="上次预览返回的计划摘要")


def _check_categories(service, plans, rows):
    """Resolve only explicit category assignments. Never use the cached label on resume."""
    categories = None
    for row in rows:
        category_id = plans[row["index"]].expected.get("standbyInt1")
        if row["status"] != "ready" or not category_id:
            continue
        if categories is None:
            categories = service.categories(refresh=True, persist=False)
        category = categories.get(category_id)
        if not category or category.get("delete") or category.get("deleting"):
            row.update(status="conflict", reason="目标分类已不存在")
        else:
            row["category_name"] = category["categoryName"]


def _review_id(batch, rows):
    # Bind approval to account, version, frozen payloads and eligibility, not to the current clock.
    raw = json.dumps(
        [batch, rows], ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    )
    return hashlib.sha256(raw.encode("utf8")).hexdigest()[:24]


def _repair_history(history, batch, tasks, rows):
    """Only repair an interrupted record when the full editable state agrees."""
    from .recovery import _fields

    remote = {t["taskId"]: t for t in tasks}
    for row in rows:
        prev = batch["items"][row["index"]]
        op = prev["operation_id"]
        if (
            not op
            or row["status"] != "verified"
            or prev["status"] not in ("in_flight", "unknown", "unverified")
        ):
            continue
        saved = history.get(op)
        live = remote.get(row["task_id"])
        if saved["verified"]:
            continue
        if (
            not live
            or saved["before"] != prev["before"]
            or saved["after"]["taskId"] != row["task_id"]
        ):
            raise ConflictError("批次与原历史记录不一致，无法确认恢复")
        version = live.get("version")
        original = prev["task"].get("version", 0)
        if (
            type(version) is not int
            or version <= original
            # A finalized, non-reversible record may predate its journal marker
            # if the process died after a newer remote revision was observed.
            or (
                prev["status"] in ("in_flight", "unknown")
                and saved["after"].get("version") != original
            )
            or ("ack_version" in prev and prev["ack_version"] != version)
            or (
                prev["status"] == "unverified"
                and saved["after"].get("version") != version
                and not (
                    prev.get("ack_version") == version and saved["after"].get("version") == original
                )
            )
            or _fields(live) != _fields(prev["task"])
        ):
            row["history_status"] = "manual_check"
            continue
        history.finalize(op, live, verified=True)
        row["history_status"] = "repaired"


def run(args):
    from .cli import emit, get_history, get_service
    from .writes import execute

    service = get_service()
    history = get_history(service)
    journal = journal_for(service, history)
    if args.action == "list":
        batches = journal.list_pending()
        return emit(
            args,
            {"batches": batches, "total": len(batches)},
            "\n".join(
                f"{b['batch_id']}  {b['command']}  待核对 {b['remaining']}/{b['total']}"
                for b in batches
            )
            or "没有待处理批次",
        )
    bid = args.batch_id
    if args.action == "inspect":
        batch = journal.load(bid)
        plans = journal.plans(bid)
        rows = [
            dict(p.summary(), index=i, status=entry["status"], operation_id=entry["operation_id"])
            for i, (p, entry) in enumerate(zip(plans, batch["items"], strict=False))
        ]
        return emit(
            args,
            {"batch_id": bid, "original_command": batch["command"], "results": rows},
            "\n".join(f"{r['status']}  {p.describe()}" for r, p in zip(rows, plans, strict=False)),
        )
    resume = args.action == "resume"
    if resume and not args.dry_run and not (args.yes and args.plan_id):
        raise InputError("先用 pending resume <批次> --dry-run 核对，再传 --plan-id 和 --yes")
    if resume and args.dry_run and args.plan_id:
        raise InputError("预览时不要指定 --plan-id")
    # Without --yes even reconcile does not touch the journal or task cache.
    with ExitStack() as stack:
        if args.yes:
            stack.enter_context(PrivateStore(history.root).lock("submission"))
            stack.enter_context(journal.lock(bid))
        batch = journal.load(bid)
        plans = journal.plans(bid)
        tasks = service.snapshot_full(persist=False)
        rows = journal.reconcile(bid, tasks)
        _check_categories(service, plans, rows)
        if batch != journal.load(bid):
            raise ConflictError("核对期间批次发生变化，请重新预览")
        digest = _review_id(batch, rows)
        ready = [r["index"] for r in rows if r["status"] == "ready"]
        blocked = sum(r["status"] in ("blocked", "conflict") for r in rows)
        if resume and args.yes and digest != args.plan_id:
            raise ConflictError("计划或远端状态已变化，请重新预览并确认")
        if args.yes:
            _repair_history(history, batch, tasks, rows)
            journal.reconcile(bid, tasks, persist=True)
        if resume and args.yes and ready:
            return execute(
                args,
                service,
                [plans[i] for i in ready],
                batch=TrackedBatch(journal, bid, ready, rows),
            )
        descriptions = []
        for r, p in zip(rows, plans, strict=False):
            if r["status"] == "ready":
                r.update(p.summary())
                descriptions.append("ready  " + p.describe())
                if "category_name" in r:
                    descriptions.append(f"  当前分类：{r['category_name']}")
            else:
                descriptions.append(f"{r['status']}  {r['task_id']}  {r['reason']}")
        data = {
            "batch_id": bid,
            "results": rows,
            "affected": len(ready) if resume else 0,
            "ready": len(ready),
            "blocked": blocked,
            "committed": False,
            "dry_run": not args.yes,
            "plan_id": digest if resume and not args.yes else None,
        }
        if resume and not args.yes:
            descriptions.append(f"计划 ID：{digest}；只会继续 ready 项。")
        descriptions.append(f"可继续 {len(ready)} 条，需人工检查 {blocked} 条，本次未提交。")
        if any(r.get("history_status") == "manual_check" for r in rows):
            data.setdefault("warnings", []).append(
                "部分任务状态已符合计划，但历史版本不确定，禁止自动撤回"
            )
        if blocked:
            data.setdefault("warnings", []).append("存在无法安全继续的任务，已排除，需人工核对")
        emit(args, data, "\n".join(descriptions))
