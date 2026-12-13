"""凭证加载：env > creds_file > legacy LevelDB。"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import stat
from dataclasses import dataclass, field
from pathlib import Path

LOCAL_STORAGE_DIR = Path.home() / "Library/Application Support/todo-list/Local Storage/leveldb"
CREDS_FILE = Path.home() / ".todo-cli-creds.json"


class CredentialError(RuntimeError):
    """凭证缺失、损坏或配置不安全。"""

    def __init__(self, message: str, hint: str | None = None):
        super().__init__(message)
        self.hint = hint


@dataclass(frozen=True)
class Credentials:
    token: str = field(repr=False)
    user_id: int
    user_name: str = ""
    source: str = ""
    file_mtime: float | None = None

    @property
    def token_fingerprint(self) -> str:
        """用于缓存隔离的不可逆短指纹，不保存明文 token。"""
        return hashlib.sha256(self.token.encode()).hexdigest()[:16]


def _validate(
    token: object,
    user_id: object,
    user_name: object,
    source: str,
    *,
    file_mtime: float | None = None,
) -> Credentials:
    if not isinstance(token, str) or not token.strip():
        raise CredentialError(f"{source} 中缺少合法 token")
    if type(user_id) not in (str, int) or (isinstance(user_id, str) and not user_id.isdecimal()):
        raise CredentialError(f"{source} 中的 userId 不是合法数字")
    try:
        uid = int(user_id)
    except (TypeError, ValueError, OverflowError) as exc:
        raise CredentialError(f"{source} 中的 userId 不是合法数字") from exc
    if uid <= 0:
        raise CredentialError(f"{source} 中的 userId 必须大于 0: {uid}")
    name = user_name if isinstance(user_name, str) else ""
    return Credentials(token, uid, name, source, file_mtime)


def _load_from_env() -> Credentials | None:
    token = os.environ.get("TODO_CLI_TOKEN")
    user_id = os.environ.get("TODO_CLI_USER_ID")
    user_name = os.environ.get("TODO_CLI_USER_NAME", "")
    if token and user_id:
        return _validate(token, user_id, user_name, "env")
    if token is not None or user_id is not None:
        raise CredentialError(
            "TODO_CLI_TOKEN / TODO_CLI_USER_ID 只设了一个",
            "两个都要设；或两个都不设，让 CLI 读取本机凭证文件",
        )
    return None


def _load_from_creds_file(path: Path | None = None) -> Credentials | None:
    path = path or CREDS_FILE
    if path.is_symlink():
        raise CredentialError(f"凭证文件不能是符号链接: {path}")
    extra_flags = getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        with open(
            path,
            encoding="utf-8",
            opener=lambda name, flags: os.open(name, flags | extra_flags),
        ) as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise CredentialError(f"凭证路径必须是普通文件: {path}")
            mode = stat.S_IMODE(info.st_mode)
            if mode & 0o077:
                raise CredentialError(
                    f"凭证文件权限过宽: {oct(mode)}",
                    f"执行 chmod 600 {path}",
                )
            data = json.load(stream)
    except FileNotFoundError:
        return None
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        if isinstance(exc, OSError) and exc.errno == errno.ELOOP:
            raise CredentialError(f"凭证文件不能是符号链接: {path}") from exc
        raise CredentialError(
            f"凭证文件已存在但无法读取: {path}",
            "检查凭证文件，或设置 TODO_CLI_TOKEN + TODO_CLI_USER_ID",
        ) from exc
    if not isinstance(data, dict):
        raise CredentialError(f"凭证文件格式错误，应为 JSON 对象: {path}")
    return _validate(
        data.get("token"),
        data.get("userId"),
        data.get("userName", ""),
        "creds_file",
        file_mtime=info.st_mtime,
    )


def _extract_object_around(text: str, hit: int) -> dict | None:
    left = max(0, hit - 8000)
    open_idx = text.rfind("{", left, hit)
    if open_idx < 0:
        return None
    depth = 0
    in_string = False
    escaped = False
    for index in range(open_idx, len(text)):
        char = text[index]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                try:
                    value = json.loads(text[open_idx : index + 1])
                except json.JSONDecodeError:
                    return None
                return value if isinstance(value, dict) else None
    return None


def _load_from_leveldb(path: Path | None = None) -> Credentials:
    path = path or LOCAL_STORAGE_DIR
    if not path.exists():
        raise CredentialError(
            "未找到可用的本地凭证",
            "请配置已有的有效凭证；若此账号已保存到钥匙串，可预览 todo auth recover --user-id <ID> --dry-run",
        )

    token_marker = '"token":"'.encode("utf-16-le")
    best: dict | None = None
    best_len = -1
    try:
        files = sorted(path.iterdir())
    except OSError as exc:
        raise CredentialError(f"无法读取 Todo清单 数据目录: {path}") from exc

    for file_path in files:
        try:
            if not file_path.is_file() or file_path.stat().st_size <= 0:
                continue
            raw = file_path.read_bytes()
        except OSError:
            continue
        cursor = 0
        while True:
            hit = raw.find(token_marker, cursor)
            if hit < 0:
                break
            cursor = hit + 1
            parity = hit & 1
            start = max(0, hit - 4000)
            start += (start & 1) ^ parity
            end = min(len(raw), hit + 8000)
            end -= (end & 1) ^ parity
            text = raw[start:end].decode("utf-16-le", errors="replace")
            token_match = re.search(r'"token"\s*:\s*"[0-9a-fA-F]{16,64}"', text)
            if not token_match:
                continue
            value = _extract_object_around(text, token_match.start())
            if not value or not value.get("token") or not value.get("userId"):
                continue
            if len(value) > best_len:
                best = value
                best_len = len(value)

    if not best:
        raise CredentialError(
            "未在 LocalStorage 中找到 token",
            "提供有效的 ~/.todo-cli-creds.json，或设置 TODO_CLI_TOKEN + TODO_CLI_USER_ID",
        )
    return _validate(best.get("token"), best.get("userId"), best.get("userName", ""), "LevelDB")


def load_credentials(*, allow_legacy: bool = True) -> Credentials:
    """返回一次命令全程复用的凭证及真实来源。"""
    env_credentials = _load_from_env()
    if env_credentials:
        return env_credentials
    file_credentials = _load_from_creds_file()
    if file_credentials:
        return file_credentials
    if not allow_legacy:
        raise CredentialError(
            "未找到有效的本地凭证。为保护绑定账号，未尝试旧版来源",
            "如已保存到本工具的钥匙串，请预览 todo auth recover --dry-run；否则请配置有效凭证",
        )
    return _load_from_leveldb()
