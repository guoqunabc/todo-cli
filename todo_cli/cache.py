"""账号隔离、原子写入的任务快照和分类缓存。"""

from __future__ import annotations

import json
import math
import os
import stat
import sys
import tempfile
import time
from pathlib import Path

from .credentials import Credentials

CACHE_SCHEMA_VERSION = 2
CACHE_PATH = Path.home() / ".cache/todo-cli/snapshot.json"
CATEGORY_CACHE_TTL = 300  # 分类变更未必推进任务版本，单独按秒过期。
_READ_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK


def _unique_fields(pairs: list[tuple[str, object]]) -> dict:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("缓存字段重复")
    return result


def _finite_float(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):
        raise ValueError("缓存数值无效")
    return value


def _open_private(path: Path) -> int:
    """离线读取时逐级固定目录，避免父目录链接和检查后替换。"""
    path = path.absolute()
    if not path.name or ".." in path.parts:
        raise ValueError("缓存路径无效")
    parents = path.parts[1:-1]
    if sys.platform == "darwin" and parents[:1] in (("var",), ("tmp",)):
        parents = ("private", *parents)  # macOS 系统临时目录别名
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    directory = os.open(path.anchor, flags)
    try:
        for name in parents:
            child = os.open(name, flags, dir_fd=directory)
            os.close(directory)
            directory = child
        info = os.fstat(directory)
        if info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise PermissionError("缓存目录不安全")
        return os.open(path.name, _READ_FLAGS, dir_fd=directory)
    finally:
        os.close(directory)


class SnapshotCache:
    def __init__(
        self,
        credentials: Credentials,
        api_base: str,
        path: Path = CACHE_PATH,
    ):
        self.credentials = credentials
        self.api_base = api_base.rstrip("/")
        self.path = path

    @property
    def categories_path(self) -> Path:
        name = (
            "categories.json"
            if self.path.name == "snapshot.json"
            else f"{self.path.name}.categories.json"
        )
        return self.path.with_name(name)

    def _identity(self) -> dict:
        return {
            "schema_version": CACHE_SCHEMA_VERSION,
            "user_id": self.credentials.user_id,
            "token_fingerprint": self.credentials.token_fingerprint,
            "api_base": self.api_base,
        }

    def _read(self, path: Path, *, tighten: bool = False, offline: bool = False) -> dict | None:
        try:
            # 只操作已打开的普通文件，避免跟随符号链接或阻塞在 FIFO 上。
            descriptor = _open_private(path) if offline else os.open(path, _READ_FLAGS)
            with os.fdopen(descriptor, "r", encoding="utf-8") as handle:
                info = os.fstat(descriptor)
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    return None
                if offline:
                    if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) not in (0o400, 0o600):
                        return None
                    data = json.load(
                        handle,
                        object_pairs_hook=_unique_fields,
                        parse_constant=_finite_float,
                        parse_float=_finite_float,
                    )
                else:
                    if tighten and stat.S_IMODE(info.st_mode) != 0o600:
                        os.fchmod(descriptor, 0o600)
                    data = json.load(handle)
        except (OSError, ValueError, RecursionError):
            return None
        if not isinstance(data, dict):
            return None
        for key, value in self._identity().items():
            if type(data.get(key)) is not type(value) or data[key] != value:
                return None
        return data

    def read_offline(self, *, categories: bool = False) -> dict | None:
        """只读同身份的私有缓存，保留时间与版本供离线服务核验。"""
        creds = self.credentials
        if (
            not isinstance(creds, Credentials)
            or type(creds.user_id) is not int
            or creds.user_id <= 0
            or not isinstance(creds.token, str)
            or not creds.token.strip()
            or not self.api_base.strip()
        ):
            return None
        return self._read(self.categories_path if categories else self.path, offline=True)

    def load(self, server_version: int, *, tighten: bool = True) -> list[dict] | None:
        from .client import valid_tasks, valid_version

        data = self._read(self.path, tighten=tighten)
        if (
            not data
            or not valid_version(server_version)
            or not valid_version(data.get("server_version"))
        ):
            return None
        if data["server_version"] != server_version or not valid_tasks(data.get("tasks")):
            return None
        return data["tasks"]

    def save(self, server_version: int, tasks: list[dict]) -> None:
        self._write(
            self.path, {"saved_at": time.time(), "server_version": server_version, "tasks": tasks}
        )

    def load_categories(self) -> list[dict] | None:
        from .client import valid_categories

        data = self._read(self.categories_path)
        if not data or not valid_categories(data.get("categories")):
            return None
        saved_at = data.get("saved_at")
        now = time.time()
        if type(saved_at) not in (int, float) or not now - CATEGORY_CACHE_TTL < saved_at <= now:
            return None
        return data["categories"]

    def save_categories(self, categories: list[dict]) -> None:
        self._write(self.categories_path, {"saved_at": time.time(), "categories": categories})

    def _write(self, path: Path, content: dict) -> None:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        payload = {**self._identity(), **content}
        temp_path: Path | None = None
        try:
            descriptor, temp_name = tempfile.mkstemp(
                prefix=f".{path.name}.",
                suffix=".tmp",
                dir=path.parent,
            )
            temp_path = Path(temp_name)
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                os.fchmod(handle.fileno(), 0o600)
                json.dump(payload, handle, ensure_ascii=False, separators=(",", ":"))
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_path, path)
            temp_path = None
        finally:
            if temp_path is not None:
                try:
                    temp_path.unlink()
                except OSError:
                    pass

    def invalidate(self) -> None:
        try:
            if self.path.exists() or self.path.is_symlink():
                self.path.unlink()
        except OSError:
            pass
