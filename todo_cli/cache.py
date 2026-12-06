"""账号隔离、原子写入的任务快照缓存。"""

from __future__ import annotations

import json
import os
import stat
import tempfile
from pathlib import Path

from .credentials import Credentials


CACHE_SCHEMA_VERSION = 2
CACHE_PATH = Path.home() / ".cache/todo-cli/snapshot.json"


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

    def load(self, server_version: int) -> list[dict] | None:
        if not self.path.exists() or self.path.is_symlink():
            return None
        try:
            os.chmod(self.path, 0o600)
            if not stat.S_ISREG(self.path.stat().st_mode):
                return None
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        if not isinstance(data, dict):
            return None
        expected = {
            "schema_version": CACHE_SCHEMA_VERSION,
            "user_id": self.credentials.user_id,
            "token_fingerprint": self.credentials.token_fingerprint,
            "api_base": self.api_base,
            "server_version": server_version,
        }
        if any(data.get(key) != value for key, value in expected.items()):
            return None
        tasks = data.get("tasks")
        if not isinstance(tasks, list) or not all(isinstance(task, dict) for task in tasks):
            return None
        return tasks

    def save(self, server_version: int, tasks: list[dict]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        payload = {
            "schema_version": CACHE_SCHEMA_VERSION,
            "user_id": self.credentials.user_id,
            "token_fingerprint": self.credentials.token_fingerprint,
            "api_base": self.api_base,
            "server_version": server_version,
            "tasks": tasks,
        }
        temp_path: Path | None = None
        try:
            descriptor, temp_name = tempfile.mkstemp(
                prefix=f".{self.path.name}.",
                suffix=".tmp",
                dir=self.path.parent,
            )
            temp_path = Path(temp_name)
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                os.fchmod(handle.fileno(), 0o600)
                json.dump(payload, handle, ensure_ascii=False, separators=(",", ":"))
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_path, self.path)
            os.chmod(self.path, 0o600)
        finally:
            if temp_path is not None and temp_path.exists():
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
