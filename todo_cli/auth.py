"""Explicit local account binding and read-only cloud authentication checks."""

from __future__ import annotations

import os
import re
import subprocess
import sys
from datetime import datetime

from . import keychain
from .auth_events import AuthEvents
from .changes import positive
from .client import API_BASE, ApiError, TodoClient
from .credentials import CredentialError, _load_from_creds_file, _load_from_env
from .errors import ConflictError, DomainError, InputError
from .state_store import PrivateStore

_PROFILE = "active_profile"
_SOURCES = ("auto", "env", "creds_file", "keychain")


def profile(store=None):
    data = (store or PrivateStore()).read(_PROFILE)
    if data is None:
        return None
    if (
        set(data) != {"schema", "user_id", "source", "offline", "disabled", "api_base"}
        or type(data["schema"]) is not int
        or data["schema"] != 1
        or data["api_base"] != API_BASE
        or type(data["user_id"]) is not int
        or data["user_id"] < 1
        or data["source"] not in _SOURCES
        or type(data["disabled"]) is not bool
        or not isinstance(data["offline"], str)
        or not re.fullmatch("(?:[0-9a-f]{16})?", data["offline"])
    ):
        raise CredentialError("本机授权配置损坏，已停止访问")
    return data


def binding(uid, source="auto", offline="", disabled=False):
    return {
        "schema": 1,
        "user_id": uid,
        "source": source,
        "offline": offline,
        "disabled": disabled,
        "api_base": API_BASE,
    }


def check_account(creds, saved):
    if saved and saved["disabled"]:
        raise CredentialError("本机授权已停用", "使用 todo auth configure 或 recover 重新授权")
    if saved and saved["user_id"] != creds.user_id:
        raise ConflictError(
            "凭证与已绑定账号不符，已阻止访问",
            "请核对账号。明确换号时使用 auth configure --switch 和目标 --user-id",
        )
    expected = os.environ.get("TODO_CLI_EXPECT_USER_ID")
    if expected is not None and str(creds.user_id) != expected:
        raise ConflictError("账号不符合 TODO_CLI_EXPECT_USER_ID 约束")


def source_credentials(source, uid=None):
    if source == "keychain":
        if os.environ.get("TODO_CLI_EXPECT_USER_ID", str(uid)) != str(uid):
            raise ConflictError("目标钥匙串账号与预期账号不一致")
        creds = keychain.load(uid)
        if creds.user_id != uid or creds.source != "keychain":
            raise CredentialError("钥匙串返回的账号不匹配")
        return creds
    if source in ("env", "auto"):
        creds = _load_from_env()
        if creds:
            return creds
    if source in ("creds_file", "auto"):
        creds = _load_from_creds_file()
        if creds:
            return creds
    raise CredentialError(
        "指定的授权来源不可用", "检查授权配置；曾保存到钥匙串时可用 todo auth recover --dry-run"
    )


def resolve(loader):
    saved = profile()
    if saved and saved["disabled"]:
        raise CredentialError("本机授权已停用", "通过 todo auth configure 或 recover 重新授权")
    if saved and saved["source"] != "auto":
        creds = source_credentials(saved["source"], saved["user_id"])
    else:
        creds = loader(allow_legacy=saved is None)
    check_account(creds, saved)
    return creds


def pin(creds):
    """Bind on first verified access. Never override an existing explicit selection."""
    store = PrivateStore()
    saved = profile(store)
    if saved is None:
        with store.lock(_PROFILE):
            saved = profile(store)
            if saved is None:
                check_account(creds, None)
                store.write(_PROFILE, binding(creds.user_id))
                return
    check_account(creds, saved)
    if saved["source"] not in ("auto", creds.source):
        raise ConflictError("命令执行期间已切换授权来源，请重新检查账号")


def before_push(creds, client):
    # First contact may be a write-only `add`. Check identity before binding the account.
    if profile() is None and client.auth_result != "ok":
        client.get_current_version()
    pin(creds)


def offline_allowed(creds):
    saved = profile()
    check_account(creds, saved)
    if not saved or saved["offline"] != creds.token_fingerprint:
        raise CredentialError(
            "此账号的当前凭证未获本机离线读取授权",
            "联网后执行 todo auth offline --enable --dry-run，确认后使用 --yes",
        )


def _notice(event):
    message = (
        "Todo清单授权失效，请检查账号" if event["event"] == "auth_revoked" else "Todo清单授权已恢复"
    )
    if event["pending_count"] is not None:
        message += f"，待核对批次 {event['pending_count']} 个"
    return message


def _desktop(event):
    # Only a fixed message and an integer count reach the macOS notification service.
    if sys.platform != "darwin" or os.environ.get("TODO_CLI_NOTIFY") != "macos":
        return
    subprocess.run(
        ["/usr/bin/osascript", "-e", f'display notification "{_notice(event)}" with title "todo-cli"'],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=True,
        timeout=3,
        env={"PATH": "/usr/bin:/bin"},
    )


def record(creds, base, result):
    """Record once per CLI invocation, never delay or replay a cloud change on observer failure."""
    warnings = []
    if result not in ("auth", "ok", "network", "protocol"):
        return {}, warnings
    try:
        events = AuthEvents(creds, base)
        count = None
        if result in ("ok", "auth") and events.status()["auth_invalid"] != (result == "auth"):
            try:
                from .batch_journal import BatchJournal

                count = len(BatchJournal(creds, base).list_pending())
            except (DomainError, OSError):
                warnings.append("待处理批次数暂不可用")
        event = events.observe(result, pending_count=count)
        if event:
            warnings.append(_notice(event))
            try:
                _desktop(event)
            except (OSError, subprocess.SubprocessError):
                warnings.append("系统通知未送达，可用 todo auth events 查看")
            return {"notification": event}, warnings
    except (OSError, DomainError):
        warnings.append("本机授权观测记录不可用，请检查状态目录权限或完整性")
    return {}, warnings


def add_auth_commands(sub):
    auth = sub.add_parser("auth", help="本机授权状态、钥匙串、离线访问与通知")
    actions = auth.add_subparsers(dest="action", required=True)
    for name, help_text in [
        ("status", "本地观测与诊断，不联网"),
        ("verify", "只读验证云端鉴权"),
        ("events", "查看授权失效和恢复通知"),
        ("history", "查看授权事件"),
        ("configure", "验证已有凭证并绑定账号"),
        ("recover", "使用已有的本工具钥匙串项恢复授权"),
        ("offline", "设置当前账号离线读取授权"),
        ("logout", "停用本机 CLI 授权，不撤销远端令牌"),
    ]:
        p = actions.add_parser(name, help=help_text)
        p.set_defaults(func=run)
        if name in ("events", "history"):
            p.add_argument("--limit", type=positive, default=20)
        if name in ("configure", "recover", "offline", "logout"):
            g = p.add_mutually_exclusive_group()
            g.add_argument("--dry-run", action="store_true", help="只检查计划，不改设置")
            g.add_argument("--yes", action="store_true", help="明确同意本次设置")
        if name in ("configure", "recover"):
            p.add_argument("--user-id", type=positive, help="预期的账号 ID")
        if name == "configure":
            p.add_argument("--source", choices=("auto", "env", "creds_file"), default="auto")
            p.add_argument(
                "--keychain", action="store_true", help="保存到 macOS 钥匙串并切换；保留原凭证"
            )
            p.add_argument("--replace", action="store_true", help="允许更新同账号已有的本工具钥匙串项")
            p.add_argument("--switch", action="store_true", help="显式改绑到 --user-id 指定的账号")
        if name == "offline":
            mode = p.add_mutually_exclusive_group(required=True)
            mode.add_argument("--enable", action="store_true")
            mode.add_argument("--disable", action="store_true")


def _time(ms):
    return (
        datetime.fromtimestamp(ms / 1000).astimezone().isoformat(timespec="seconds") if ms else "暂无"
    )


def _info(args):
    from .cli import emit, get_service

    service = get_service()
    creds = service.credentials
    tracker = AuthEvents(creds, service.client.api_base)
    if args.action in ("events", "history"):
        events = tracker.events(args.limit)
        return emit(
            args,
            {"events": events, "returned": len(events)},
            "\n".join(_time(e["time"]) + " " + _notice(e) for e in events) or "暂无授权通知",
        )
    status = tracker.status()
    current = status["current_credential"]
    saved = profile()
    enabled = bool(saved and saved["offline"] == creds.token_fingerprint)
    result = current["last_result"] or "unobserved"
    hints = {
        "unobserved": "尚未验证，请运行 todo auth verify",
        "ok": "上次鉴权通过",
        "network": "连接失败，检查网络后再验证",
        "protocol": "服务响应异常，请检查接口兼容性",
        "auth": "授权已失效，请更新有效凭证，不能靠恢复已撤销的旧令牌解决",
    }
    note = hints["auth"] if current["auth_invalid"] else hints[result]
    if status["auth_invalid"] and not current["auth_invalid"]:
        note += "。上次账号授权异常尚未确认恢复"
    data = dict(
        status,
        source=creds.source,
        account_bound=saved is not None,
        offline_enabled=enabled,
        online_checked=False,
        expires_at=None,
        diagnosis=note,
        file_mtime=creds.file_mtime,
        notification_mode="macos"
        if os.environ.get("TODO_CLI_NOTIFY") == "macos" and sys.platform == "darwin"
        else "local",
    )
    text = [
        f"凭证来源：{creds.source}",
        f"本地观测：{note}，本次未联网",
        f"当前凭证首次观测：{_time(current['first_seen'])}",
        f"最近成功：{_time(current['last_success'])}",
        f"最近失败：{_time(current['last_failure'])}",
        f"最长观测间隔：{current['longest_gap'] // 1000} 秒",
        f"凭证变更：{status['credential_changes']} 次，过期时间未知",
        f"离线读取：{'已授权' if enabled else '未授权'}",
    ]
    emit(args, data, "\n".join(text))


def _set(args):
    from .cli import emit, get_service

    if not (args.yes or args.dry_run):
        raise InputError("请先使用 --dry-run 查看设置，再以 --yes 明确确认")
    store = PrivateStore()
    old = profile(store)
    action = args.action
    creds = None
    if action == "logout" or (action == "offline" and args.disable):
        if not old:
            if action == "offline":
                return emit(
                    args,
                    {"action": action, "offline_enabled": False, "dry_run": args.dry_run},
                    "未启用离线访问",
                )
            old_uid = get_service().credentials.user_id
            new = binding(old_uid, disabled=True)
        else:
            new = dict(old, offline="", disabled=old["disabled"] or action == "logout")
    elif action == "offline":
        creds = get_service().credentials
        new = dict(old or binding(creds.user_id), offline=creds.token_fingerprint)
    else:
        if action == "configure":
            if args.replace and not args.keychain:
                raise InputError("--replace 仅适用于 --keychain")
            if args.switch and not args.user_id:
                raise InputError("切换账号须显式指定 --user-id")
            creds = source_credentials(args.source)
            target = "keychain" if args.keychain else args.source
        else:
            uid = args.user_id or (old and old["user_id"])
            if not uid:
                raise InputError("首次恢复需指定 --user-id")
            if old and old["user_id"] != uid:
                raise ConflictError("不能用其他账号的钥匙串项恢复当前账号")
            creds = source_credentials("keychain", uid)
            target = "keychain"
        if args.user_id and args.user_id != creds.user_id:
            raise ConflictError("凭证账号与 --user-id 不一致")
        if old and old["user_id"] != creds.user_id and not getattr(args, "switch", False):
            raise ConflictError("需要显式指定 --switch 和 --user-id 才可换号")
        check_account(creds, None)
        new = binding(creds.user_id, target)
    message = (
        f"账号 {new['user_id']}，来源 {new['source']}，离线读取{'启用' if new['offline'] else '关闭'}"
    )
    if action == "logout":
        message += "。仅停用本机 CLI，保留原凭证、缓存与历史，不撤销服务端登录"
    if getattr(args, "keychain", False):
        message += "。将写入本工具专用钥匙串项，原凭证文件不自动删除"
    data = {
        "action": action,
        "user_id": new["user_id"],
        "source": new["source"],
        "offline_enabled": bool(new["offline"]),
        "disabled": new["disabled"],
        "dry_run": args.dry_run,
        "applied": False,
    }
    if args.dry_run:
        return emit(args, data, "仅预览，未变更：" + message)
    if creds:
        # Explicit configuration may intentionally select a different account. Verify before switching.
        client = TodoClient(creds)
        try:
            client.get_current_version()
        except ApiError:
            if not old or (old["user_id"] == creds.user_id and old["source"] in ("auto", creds.source)):
                from .cli import capture_observation

                capture_observation(creds, client)
            raise
    with store.lock("submission"), store.lock(_PROFILE):
        if profile(store) != old:
            raise ConflictError("授权配置已变化，请重新预览")
        if getattr(args, "keychain", False):
            keychain.save(creds, replace=args.replace)
            loaded = source_credentials("keychain", creds.user_id)
            if loaded.token != creds.token:
                raise CredentialError("钥匙串回读不匹配，不切换授权来源")
        store.write(_PROFILE, new)
    if creds:
        from .cli import capture_observation

        capture_observation(creds, client)
    emit(args, dict(data, applied=True), "已应用：" + message)


def run(args):
    from .cli import doctor

    if args.action == "verify":
        return doctor(args)
    if args.action in ("status", "events", "history"):
        return _info(args)
    return _set(args)
