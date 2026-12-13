"""Terminal and structured output share one command-scoped service and parser."""

from __future__ import annotations

import argparse
import json
import plistlib
import shlex
import sys
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from xml.parsers.expat import ExpatError

from . import __version__, auth, network, queries, writes
from .changes import nonblank, parse_content
from .client import ApiError, AuthError, ProtocolError, RateLimitError, TransportError
from .credentials import CredentialError, load_credentials
from .domain import TodoService, fmt_date, fmt_time, gen_task_id
from .errors import (
    AmbiguousTaskError,
    ConflictError,
    DomainError,
    InputError,
    MutationRejectedError,
    SnapshotConsistencyError,
    TaskNotFoundError,
    WriteOutcomeUnknownError,
    WriteVerificationError,
)
from .history import HistoryStore
from .offline import OfflineCacheError, OfflineService

__all__ = ["build_parser", "entrypoint", "gen_task_id", "main"]


@dataclass
class Context:
    service: TodoService | None = None
    categories: dict | None = None
    offline: bool = False
    preview: bool = False
    observed: bool = False
    extra: tuple | None = None


_context: ContextVar[Context | None] = ContextVar("todo_cli_context", default=None)


def get_service():
    ctx = _context.get()
    if ctx is None:
        return TodoService(load_credentials())
    if ctx.service is None:
        creds = auth.resolve(load_credentials)
        online = TodoService(creds)
        if ctx.offline:
            auth.offline_allowed(creds)
            ctx.service = OfflineService(online)
        else:
            online.client.before_push = lambda: auth.before_push(creds, online.client)
            ctx.service = online
    return ctx.service


def capture_observation(creds, client):
    ctx = _context.get()
    if ctx is not None:
        ctx.extra = (creds, client)


def _finish():
    ctx = _context.get()
    if not ctx or ctx.observed or ctx.preview or ctx.offline:
        return {}, []
    ctx.observed = True
    if ctx.extra:
        creds, client = ctx.extra
    elif ctx.service:
        creds, client = ctx.service.credentials, ctx.service.client
    else:
        return {}, []
    outcome = client.auth_result
    data, warnings = auth.record(creds, client.api_base, outcome)
    # Only persist observations accepted above. A failed profile change has no bound client.
    try:
        network.flush()
    except (DomainError, OSError):
        warnings.append("本次网络统计未能保存")
    if outcome == "ok" and not ctx.extra:
        try:
            auth.pin(creds)
        except (DomainError, CredentialError, OSError):
            warnings.append("本机账号绑定未更新，继续写入前请先检查 todo auth status")
    return data, warnings


def get_history(service):
    # Historical direct command callbacks run outside a CLI invocation.
    if _context.get() is None:
        return None
    return HistoryStore(service.credentials, service.client.api_base)


def _categories(service, refresh=False, *, persist=True):
    ctx = _context.get()
    if ctx is not None and ctx.categories is not None and not refresh:
        return ctx.categories
    categories = service.categories(refresh=refresh, persist=persist)
    if ctx is not None:
        ctx.categories = categories
    return categories


def resolve_category(service, name_or_id, *, writing=False, persist=True):
    if name_or_id is None or name_or_id == "0":
        return 0
    name = nonblank(name_or_id)
    if name.isdecimal() and not writing:
        return int(name)
    # Resolve writes against fresh category names, but only once per invocation.
    ctx = _context.get()
    categories = (
        _categories(service, refresh=ctx is None or ctx.categories is None, persist=persist)
        if writing
        else _categories(service)
    )
    if writing:
        categories = {
            k: c for k, c in categories.items() if not c.get("delete") and not c.get("deleting")
        }
    if name.isdecimal():
        if int(name) in categories:
            return int(name)
    else:
        matches = [k for k, c in categories.items() if c.get("categoryName") == name]
        if len(matches) == 1:
            return matches[0]
        if matches:
            raise InputError("存在同名分类，请改用分类 ID")
    raise InputError(f"未找到分类: {name}", "用 todo cats --refresh 查看可选分类")


def confirm(prompt):
    try:
        return input(f"{prompt} [y/N] ").strip().lower() in ("y", "yes")
    except (EOFError, KeyboardInterrupt):
        return False


def emit(args, data, text):
    ctx = _context.get()
    extra, notices = _finish()
    data = {**data, **extra}
    warnings = list(data.get("warnings", [])) + notices
    if ctx and ctx.offline and isinstance(ctx.service, OfflineService):
        snapshot = ctx.service.metadata
        stamp = (
            datetime.fromtimestamp(snapshot["saved_at"]).astimezone().isoformat(timespec="seconds")
        )
        data.update(offline=True, snapshot=snapshot)
        warnings.append(f"离线只读：快照时间 {stamp}，数据可能已过期")
    if ctx and ctx.service and ctx.service.last_cache_warning:
        warnings.append(ctx.service.last_cache_warning)
    warnings = list(dict.fromkeys(warnings))
    if getattr(args, "json", False):
        print(
            json.dumps(
                {"ok": True, "command": args.cmd, **data, "warnings": warnings},
                ensure_ascii=False,
                allow_nan=False,
            )
        )
    else:
        print(text)
        for warning in warnings:
            print(f"  ⚠ {warning}", file=sys.stderr)


def error_info(exc):
    codes = [
        (InputError, "invalid_input"),
        (CredentialError, "credentials"),
        (OfflineCacheError, "offline_cache"),
        (AuthError, "auth"),
        (RateLimitError, "rate_limited"),
        (TransportError, "network"),
        (ProtocolError, "protocol"),
        (TaskNotFoundError, "not_found"),
        (AmbiguousTaskError, "ambiguous"),
        (MutationRejectedError, "rejected"),
        (WriteOutcomeUnknownError, "write_unknown"),
        (WriteVerificationError, "verification_failed"),
        (ConflictError, "conflict"),
        (SnapshotConsistencyError, "snapshot_unstable"),
        (KeyboardInterrupt, "interrupted"),
        (ApiError, "api"),
        (OSError, "io"),
    ]
    code = next((c for cls, c in codes if isinstance(exc, cls)), "domain")
    info = {"code": code, "message": str(exc) or "操作中断，请先核对远端状态"}
    if isinstance(exc, RateLimitError):
        info["retry_after"] = exc.retry_after
    if getattr(exc, "hint", None):
        info["hint"] = exc.hint
    if isinstance(exc, AmbiguousTaskError):
        info["candidates"] = [
            {"task_id": t["taskId"], "title": t.get("taskContent")} for t in exc.candidates[:10]
        ]
    return info


def _installed_app_version():
    for applications in (Path("/Applications"), Path.home() / "Applications"):
        try:
            with (applications / "Todo清单.app/Contents/Info.plist").open("rb") as stream:
                info = plistlib.load(stream)
        except (OSError, ValueError, ExpatError):
            continue
        if isinstance(info, dict):
            version = info.get("CFBundleShortVersionString") or info.get("CFBundleVersion")
            if isinstance(version, str) and version:
                return version
    return None


def doctor(args):
    version = _installed_app_version()
    data = {"app_version": version, "authenticated": False, "source": None}
    lines = [f"macOS 应用版本: {version or '未检测到'}"]

    def report():
        try:
            data["network"] = network.snapshot()
            lines.append(queries.cooldown_text(data["network"]))
        except (DomainError, OSError):
            data["warnings"] = ["本机网络统计不可用，无法判断限流冷却时间"]
        emit(args, data, "\n".join(lines))

    try:
        service = get_service()
        c = service.credentials
        data.update(source=c.source, file_mtime=c.file_mtime)
        lines.append(f"凭证来源: {c.source}")
        if c.file_mtime is not None:
            lines.append(
                f"凭证文件更新时间: {datetime.fromtimestamp(c.file_mtime).astimezone():%Y-%m-%d %H:%M:%S %z}"
            )
        server = service.client.get_current_version()
    except (ApiError, CredentialError) as exc:
        if isinstance(exc, CredentialError):
            lines.append("凭证来源: 未能加载")
            message = str(exc)
        elif isinstance(exc, AuthError):
            message = "云端鉴权失败，现有凭证已失效"
        elif isinstance(exc, RateLimitError):
            message = "云端限流（429），暂时无法确认凭证"
        elif isinstance(exc, TransportError):
            message = "云端连接失败，暂时无法确认凭证"
        else:
            message = "云端接口返回异常，暂时无法确认凭证"
        error = error_info(exc)
        hint = {
            "credentials": getattr(exc, "hint", None)
            or "检查所选凭证来源；若已保存到钥匙串，预览 todo auth recover --dry-run",
            "auth": "请通过官方途径重新授权并更新凭证，已撤销的旧令牌不能恢复。",
            "rate_limited": exc.hint,
            "network": "检查连接后重试只读验证；已授权离线读取时可使用 todo today --offline。",
        }.get(error["code"], "请检查服务端响应兼容性，不要重复提交写操作。")
        data.update(ok=False, error={**error, "message": message, "hint": hint})
        report()
        if not args.json:
            print(f"✗ {message}\n  {hint}", file=sys.stderr)
        raise SystemExit(1) from exc
    data.update(authenticated=True, server_version=server)
    lines.append(f"云端鉴权: 通过（任务同步版本 {server}）")
    report()


def account(args):
    c = get_service().credentials
    data = {
        "user_id": c.user_id,
        "user_name": c.user_name,
        "source": c.source,
        "token_fingerprint": c.token_fingerprint,
    }
    if args.cmd == "export-creds" and not args.json:
        if c.source == "keychain":
            raise CredentialError("钥匙串模式禁止明文导出")
        print(f"export TODO_CLI_USER_ID={c.user_id}")
        print(f"export TODO_CLI_TOKEN={shlex.quote(c.token)}")
        if c.user_name:
            print(f"export TODO_CLI_USER_NAME={shlex.quote(c.user_name)}")
        return
    if args.cmd == "export-creds":
        data.update(redacted=True, warnings=["JSON 仅提供脱敏元数据，不含可用凭证"])
    emit(
        args,
        data,
        f"userId   : {c.user_id}\nuserName : {c.user_name}\n指纹     : {c.token_fingerprint}  (来源: {c.source})",
    )


def parse(args):
    fields = parse_content(args.content)
    due, reminder = fmt_date(fields["todoTime"]), fmt_time(fields["reminderTime"])
    emit(
        args,
        dict(**fields, date=due or None, reminder=reminder or None),
        f"标题: {fields['taskContent']}\n日期: {due or '无'}\n提醒: {reminder or '无'}",
    )


# Compatibility wrappers for callers using the previous command functions.
def cmd_add(args):
    args.cmd = "add"
    return writes.run(args)


def cmd_rm(args):
    args.cmd = "rm"
    return writes.run(args)


class Parser(argparse.ArgumentParser):
    def __init__(self, *a, **kw):
        super().__init__(*a, allow_abbrev=False, **kw)
        self.add_argument(
            "--json", action="store_true", default=argparse.SUPPRESS, help="仅输出一份 JSON 结果"
        )

    def error(self, message):
        raise InputError(message)


def build_parser():
    from .pending import add_pending_commands
    from .recovery import add_recovery_commands

    parser = Parser(prog="todo", description="Todo清单 CLI（云直连）")
    parser.add_argument(
        "--version", action="version", version=f"todo-cli {__version__}", help="显示版本后退出"
    )
    parser.set_defaults(json=False)
    sub = parser.add_subparsers(dest="cmd", required=True)
    auth.add_auth_commands(sub)
    queries.add_read_commands(sub)
    writes.add_write_commands(sub)
    add_recovery_commands(sub)
    add_pending_commands(sub)
    for name, label, fn in [
        ("whoami", "当前账号和凭证指纹", account),
        ("doctor", "检查版本及云端鉴权", doctor),
        ("export-creds", "导出 shell 凭证，JSON 模式仅返回脱敏信息", account),
    ]:
        sub.add_parser(name, help=label).set_defaults(func=fn)
    p = sub.add_parser("parse", help="本地预览中文日期解析")
    p.add_argument("content", type=nonblank)
    p.set_defaults(func=parse)
    return parser


def main(argv=None):
    token = _context.set(Context())
    try:
        argv = list(sys.argv[1:] if argv is None else argv)
        if argv in (["--version", "--json"], ["--json", "--version"]):
            print(
                json.dumps(
                    {"ok": True, "command": "version", "version": __version__, "warnings": []}
                )
            )
            return
        args = build_parser().parse_args(argv)
        ctx = _context.get()
        ctx.offline = getattr(args, "offline", False)
        ctx.preview = getattr(args, "dry_run", False) or (
            args.cmd == "pending" and not getattr(args, "yes", False)
        )
        with network.collect(enabled=not (ctx.preview or ctx.offline)):
            try:
                args.func(args)
            except (CredentialError, ApiError, DomainError, OSError, KeyboardInterrupt) as exc:
                exc.observation = _finish()
                raise
    finally:
        _context.reset(token)


def entrypoint(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    try:
        main(argv)
    except (CredentialError, ApiError, DomainError, OSError, KeyboardInterrupt) as exc:
        info = error_info(exc)
        extra, notices = getattr(exc, "observation", ({}, []))
        flags = argv[: argv.index("--")] if "--" in argv else argv
        if "--json" in flags:
            cmd = next((a for a in flags if not a.startswith("-")), None)
            print(
                json.dumps(
                    {"ok": False, "command": cmd, "error": info, "warnings": notices, **extra},
                    ensure_ascii=False,
                )
            )
        else:
            print(f"✗ {info['message']}", file=sys.stderr)
            for notice in notices:
                print(f"⚠ {notice}", file=sys.stderr)
            if "hint" in info:
                print(info["hint"], file=sys.stderr)
            for item in info.get("candidates", []):
                print(f"  {item['task_id']}  {item['title']}", file=sys.stderr)
        raise SystemExit(
            130 if isinstance(exc, KeyboardInterrupt) else 2 if isinstance(exc, InputError) else 1
        ) from exc
