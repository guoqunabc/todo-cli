"""Submit approved non-destructive groups once; verify all members against one snapshot."""

from __future__ import annotations

from .client import (
    AmbiguousWriteError,
    ApiError,
    AuthError,
    ProtocolError,
    valid_acks,
    valid_version,
)
from .credentials import CredentialError
from .errors import ConflictError, DomainError, MutationRejectedError

_ERRORS = (ApiError, CredentialError, DomainError, OSError, KeyboardInterrupt)


def _preflight(args, service, group, *, subsequent):
    from .writes import duplicate, recheck_categories, verify_current

    if subsequent and args.cmd == "import":
        recheck_categories(args, service, group)

    if args.cmd == "import" and not args.check_duplicate:
        return
    latest = service.snapshot_fetch()
    for change in group:
        verify_current(change, latest)
        if change.before is None and any(duplicate(change, t) for t in latest):
            raise ConflictError("提交前出现同名同日任务，停止新增")


def _receipts(service, group):
    # Never use positional matching. A malformed envelope cannot prove ANY rejection.
    try:
        acks = service.client.push_tasks([change.task for change in group])
    except (AmbiguousWriteError, ProtocolError):
        return {}
    if not valid_acks(acks, {change.id for change in group}):
        return {}
    return {ack["taskId"]: ack for ack in acks}


def _verify(service, group, rows, store, batch, indices):
    from .cli import error_info
    from .writes import can_revert

    acks = _receipts(service, group)
    floor = max(change.task["version"] for change in group)
    for change, row in zip(group, rows, strict=True):
        ack = acks.get(change.id)
        if ack and not ack["succeed"]:
            row.update(
                status="failed",
                committed=False,
                error=error_info(MutationRejectedError("服务端拒绝任务写入")),
            )
        elif ack and ack["version"] >= change.task["version"]:
            row.update(status="unverified", committed=True, version=ack["version"])
            floor = max(floor, ack["version"])
        else:
            row.update(status="unknown", committed=None)
    if all(row["status"] == "failed" for row in rows):
        return
    # A crash during readback must not lose the minimum version required for reconciliation.
    if acks:
        batch.mark_many(
            [
                (i, "failed" if r["status"] == "failed" else "in_flight", r["operation_id"])
                for i, r in zip(indices, rows, strict=True)
            ],
            versions={
                i: r["version"] for i, r in zip(indices, rows, strict=True) if "version" in r
            },
        )
    try:
        snapshot = service.snapshot_full(min_version=floor)
    except _ERRORS as exc:
        service.cache.invalidate()
        for row in rows:
            if row["status"] != "failed":
                row["error"] = error_info(exc)
                row["warnings"].append("云端状态待核验，请先核对批次，不要重发")
        return
    remote = {t["taskId"]: t for t in snapshot}
    for change, row in zip(group, rows, strict=True):
        if row["status"] == "failed":
            continue
        live = remote.get(change.id)
        version = live.get("version") if live else None
        uncertain = row["committed"] is None
        if (
            not valid_version(version)
            or version < row.get("version", 0)
            or (uncertain and version <= change.task["version"])
        ):
            row["error"] = {
                "code": "write_unknown" if uncertain else "verification_pending",
                "message": "远端任务缺失或版本不足，请核对批次",
            }
            service.cache.invalidate()
            continue
        if not change.verify([live]):
            if not uncertain:
                row["status"] = "mismatch"
            row["error"] = {
                "code": "write_unknown" if uncertain else "verification_failed",
                "message": "回读内容与计划不一致，不会自动重发",
            }
            continue
        row.update(
            status="verified",
            verified=True,
            committed=True,
            version=row.get("version", version),
            recovered_from_ambiguous=uncertain,
        )
        reversible = can_revert(change, live, row["version"], row["warnings"])
        try:
            store.finalize(row["operation_id"], live, verified=reversible)
        except (DomainError, OSError):
            row["warnings"].append("云端已提交，但本地历史未能更新")
    if service.last_cache_warning:
        rows[0]["warnings"].append(service.last_cache_warning)


def _submit_group(args, service, store, batch, indices, group, rows):
    from .cli import error_info

    in_flight = False
    failure = None
    try:
        _preflight(args, service, group, subsequent=rows[0]["group"] > 1)
        for change, row in zip(group, rows, strict=True):
            row["operation_id"] = store.record(
                change.before, change.task, change.action, verified=False
            )
        batch.mark_many(
            [(i, "in_flight", r["operation_id"]) for i, r in zip(indices, rows, strict=True)]
        )
        in_flight = True
        _verify(service, group, rows, store, batch, indices)
    except _ERRORS as exc:
        failure = error_info(exc)
        uncertain = (
            in_flight
            and not getattr(exc, "push_not_sent", False)
            and not isinstance(exc, (AuthError, CredentialError))
        )
        for row in rows:
            if row["status"] == "pending":
                row.update(
                    status="unknown" if uncertain else "failed",
                    committed=None if uncertain else False,
                    error=failure,
                )
    try:
        batch.mark_many(
            [(i, r["status"], r.get("operation_id")) for i, r in zip(indices, rows, strict=True)],
            versions={
                i: r["version"]
                for i, r in zip(indices, rows, strict=True)
                if r["status"] in ("unverified", "mismatch")
            },
        )
    except (DomainError, OSError, KeyboardInterrupt) as exc:
        rows[0]["warnings"].append("批次日志未更新，继续前请核对云端状态")
        failure = failure or error_info(exc)
    # A per-item rejection must not mask interruption or a shared cooldown during readback.
    errors = ([failure] if failure else []) + [r["error"] for r in rows if r.get("error")]
    priority = {"interrupted": 0, "rate_limited": 1}
    return min(errors, key=lambda e: priority.get(e["code"], 2), default=None)


def submit_groups(args, service, store, batch, plans, results):
    indices = [i for i, p in enumerate(plans) if p.expected]
    failure = None
    for start in range(0, len(indices), args.batch_size):
        chunk = indices[start : start + args.batch_size]
        rows = [results[i] for i in chunk]
        for row in rows:
            row.update(group=start // args.batch_size + 1, warnings=[])
        failure = _submit_group(args, service, store, batch, chunk, [plans[i] for i in chunk], rows)
        if failure:
            break
    skipped = []
    for i, row in enumerate(results):
        if row["status"] == "pending":
            row["status"] = "skipped"
            skipped.append((i, "skipped", None))
    warnings = [w for r in results for w in r.get("warnings", [])]
    if skipped:
        try:
            batch.mark_many(skipped)
        except (DomainError, OSError, KeyboardInterrupt):
            warnings.append("未发送项的日志未更新，请先核对批次")
    labels = {
        "verified": "已核验",
        "unknown": "结果未知",
        "mismatch": "回读不符",
        "failed": "失败",
        "unchanged": "无需变更",
        "skipped": "未执行",
        "unverified": "已提交待核验",
    }
    text = [f"{labels[r['status']]}  {r['task_id']}  {r['title']}" for r in results]
    if failure:
        text.append(failure["message"])
    return failure, warnings, text
