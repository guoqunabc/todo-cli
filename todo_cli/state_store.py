"""本地私有状态。操作锁由调用方持有，单次读写另用目录锁。"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import secrets
import stat
import sys
from contextlib import contextmanager
from pathlib import Path

from .errors import DomainError

_NAME = re.compile(r"[A-Za-z0-9_-]{1,180}")
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_MAX_BYTES = 64 * 1024 * 1024


@contextmanager
def _safe_errors():
    try:
        yield
    except DomainError:
        raise
    except Exception:  # noqa: BLE001 - redact even unexpected filesystem and codec failures
        # 系统错误可能带有路径，编解码异常可能包含原文。
        raise DomainError("本地状态读写失败，请检查权限和文件完整性") from None


def _check_name(key: str) -> None:
    if type(key) is not str or not _NAME.fullmatch(key):
        raise DomainError("本地状态键无效")


def _check_file(fd: int) -> int:
    info = os.fstat(fd)
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.geteuid()
        or stat.S_IMODE(info.st_mode) != 0o600
        or info.st_nlink != 1
    ):
        raise DomainError("本地状态文件必须是当前用户的私有普通文件（0600）")
    return info.st_size


def _encode(item: dict) -> bytes:
    return json.dumps(
        item, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")


def _pack(key: str, data: dict) -> bytes:
    item = {"key": key, "data": data}
    item["sha256"] = hashlib.sha256(_encode(item)).hexdigest()
    return _encode(item)


def _read(directory: int, key: str) -> dict | None:
    try:
        fd = os.open(key + ".json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as stream:
        if _check_file(fd) > _MAX_BYTES:
            raise DomainError("本地状态文件过大")
        raw = stream.read(_MAX_BYTES + 1)
    item = json.loads(raw.decode("utf-8"))
    data = item.get("data") if isinstance(item, dict) else None
    # 核对完整规范编码，同时拒绝错放文件、重复字段和非有限数值。
    if not isinstance(data, dict) or len(raw) > _MAX_BYTES or _pack(key, data) != raw:
        raise DomainError("本地状态文件已损坏或与键不匹配")
    return data


def _open_dir(parent: int, name: str, create: bool) -> int:
    try:
        return os.open(name, _DIR_FLAGS, dir_fd=parent)
    except FileNotFoundError:
        if not create:
            raise
    try:
        os.mkdir(name, 0o700, dir_fd=parent)
    except FileExistsError:
        pass  # 其他进程可能刚创建，仍须逐级检查。
    else:
        os.fsync(parent)
    return os.open(name, _DIR_FLAGS, dir_fd=parent)


class PrivateStore:
    def __init__(self, root: Path | None = None):
        with _safe_errors():
            self.root = Path(root) if root is not None else Path.home() / ".local/share/todo-cli"

    @contextmanager
    def _directory(self, *, create: bool = False):
        path = self.root.absolute()
        if not path.name or ".." in path.parts:
            raise DomainError("本地状态目录无效")
        parents = path.parts[1:-1]
        if sys.platform == "darwin" and parents[:1] in (("var",), ("tmp",)):
            parents = ("private", *parents)  # macOS 系统临时目录别名
        fd = os.open(path.anchor, _DIR_FLAGS)
        try:
            for index, name in enumerate((*parents, path.name, "state")):
                try:
                    child = _open_dir(fd, name, create)
                except FileNotFoundError:
                    if create:
                        raise
                    yield None
                    return
                os.close(fd)
                fd = child
                if index >= len(parents):
                    info = os.fstat(fd)
                    if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
                        raise DomainError("本地状态目录必须由当前用户持有，权限应为 0700")
            fcntl.flock(fd, fcntl.LOCK_EX if create else fcntl.LOCK_SH)
            yield fd
        finally:
            os.close(fd)

    def read(self, key: str) -> dict | None:
        _check_name(key)
        with _safe_errors(), self._directory() as directory:
            return None if directory is None else _read(directory, key)

    def keys(self, prefix: str) -> list[str]:
        if type(prefix) is not str or prefix:
            _check_name(prefix)
        with _safe_errors(), self._directory() as directory:
            if directory is None:
                return []
            result = []
            for name in os.listdir(directory):
                if name.startswith(prefix) and name.endswith(".json"):
                    key = name[:-5]
                    _check_name(key)
                    if _read(directory, key) is None:
                        raise DomainError("本地状态文件在读取期间丢失")
                    result.append(key)
            return sorted(result)

    def write(self, key: str, data: dict) -> None:
        _check_name(key)
        with _safe_errors():
            if not isinstance(data, dict):
                raise DomainError("本地状态必须是 JSON 对象")
            raw = _pack(key, data)
            if len(raw) > _MAX_BYTES or json.loads(raw)["data"] != data:
                raise DomainError("本地状态过大或含有无法无损保存的值")
            with self._directory(create=True) as directory:
                _read(directory, key)  # 禁止用新值覆盖损坏或不安全的旧文件。
                temp = f".{secrets.token_hex(16)}.tmp"
                flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
                fd = os.open(temp, flags, 0o600, dir_fd=directory)
                try:
                    with os.fdopen(fd, "wb") as stream:
                        os.fchmod(fd, 0o600)
                        _check_file(fd)
                        stream.write(raw)
                        stream.flush()
                        os.fsync(fd)
                    os.replace(temp, key + ".json", src_dir_fd=directory, dst_dir_fd=directory)
                except BaseException:
                    os.unlink(temp, dir_fd=directory)
                    raise
                os.fsync(directory)

    @contextmanager
    def lock(self, key: str):
        """非阻塞操作锁。保留锁文件，避免并发打开不同 inode。"""
        _check_name(key)
        fd = None
        try:
            with _safe_errors(), self._directory(create=True) as directory:
                flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
                fd = os.open(key + ".lock", flags, 0o600, dir_fd=directory)
                if _check_file(fd) != 0:
                    raise DomainError("本地状态锁文件异常")
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    raise DomainError("本地状态操作正在进行，请稍后再试") from None
            # 此时已释放目录锁，不拦截调用方的业务异常。
            yield
        finally:
            if fd is not None:
                with _safe_errors():
                    os.close(fd)
