"""按账号和 API 隔离的本地操作记录与完整任务备份。"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import secrets
import stat
import sys
import time
from contextlib import contextmanager
from pathlib import Path

from .credentials import Credentials
from .errors import DomainError

_MAX_BYTES = 64 * 1024 * 1024
_ID = re.compile(r"(op|bk)-([0-9]{19})-[0-9a-f]{16}")
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


def _check_id(identifier: str, kind: str) -> int:
    match = _ID.fullmatch(identifier) if isinstance(identifier, str) else None
    if not match or match[1] != kind:
        raise DomainError("操作或备份 ID 无效")
    return int(match[2]) // 1_000_000


def _label(value: object) -> bool:
    return isinstance(value, str) and bool(value) and value == value.strip() and value.isprintable()


def _encode(data: dict) -> bytes:
    return json.dumps(
        data,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")


def _open_dir(parent: int, name: str, create: bool) -> int:
    try:
        return os.open(name, _DIR_FLAGS, dir_fd=parent)
    except FileNotFoundError:
        if not create:
            raise
    try:
        os.mkdir(name, 0o700, dir_fd=parent)
    except FileExistsError:
        pass  # 其他进程并发创建，仍须以 O_NOFOLLOW 打开并检查权限。
    return os.open(name, _DIR_FLAGS, dir_fd=parent)


class HistoryStore:
    """每项一个 JSON 文件。ID 按生成时间排序，created_at 的单位为毫秒。"""

    def __init__(self, credentials: Credentials, api_base: str, root: Path | None = None):
        self.root = Path(root) if root is not None else Path.home() / ".local/share/todo-cli"
        self._user_id = credentials.user_id
        if type(self._user_id) is not int or self._user_id <= 0:
            raise DomainError("历史存储账号无效")
        if not _label(api_base) or not api_base.rstrip("/"):
            raise DomainError("历史存储 API 地址无效")
        self._api_hash = hashlib.sha256(api_base.rstrip("/").encode()).hexdigest()
        self._scope = f"{self._user_id}-{self._api_hash}"
        self._credentials = credentials

    @contextmanager
    def _directory(self, kind: str, *, write: bool = False, create: bool = False):
        # 逐级打开并固定目录描述符，后续读写不再解析完整路径。
        path = self.root.absolute()
        if not path.name or ".." in path.parts:
            raise DomainError("历史存储目录无效")
        parents = path.parts[1:-1]
        if sys.platform == "darwin" and parents[:1] in (("var",), ("tmp",)):
            parents = ("private", *parents)  # macOS 系统临时目录别名
        fd = None
        try:
            fd = os.open(path.anchor, _DIR_FLAGS)
            folder = "history" if kind == "op" else "backups"
            for index, name in enumerate((*parents, path.name, self._scope, folder)):
                try:
                    child = _open_dir(fd, name, create)
                except FileNotFoundError:
                    if create or write:
                        raise
                    yield None
                    return
                os.close(fd)
                fd = child
                if index >= len(parents):
                    info = os.fstat(fd)
                    if info.st_uid != os.geteuid() or info.st_mode & 0o077:
                        raise DomainError("历史存储目录必须由当前用户持有，权限应为 0700")
            if write:
                # 串行化同一目录中的检查与替换，防止重复确认覆盖已核验的记录。
                fcntl.flock(fd, fcntl.LOCK_EX)
            yield fd
        except FileNotFoundError as exc:
            raise DomainError("未找到指定的历史记录或备份") from exc
        except OSError as exc:
            raise DomainError(f"历史记录或备份读写失败: {exc.strerror or exc}") from exc
        except (ValueError, TypeError, OverflowError, RecursionError) as exc:
            raise DomainError("历史记录或备份内容无效或已损坏") from exc
        finally:
            if fd is not None:
                os.close(fd)

    def _check_json(self, value: object) -> None:
        # 不让 JSON 编码器静默转换非字符串键、元组等，也不在任务中夹带凭证。
        if isinstance(value, dict):
            for key, item in value.items():
                if not isinstance(key, str) or key.lower().replace("_", "") in (
                    "token",
                    "accesstoken",
                    "refreshtoken",
                    "authorization",
                ):
                    raise DomainError("历史记录或备份含非法字段或凭证")
                self._check_json(item)
        elif isinstance(value, list):
            for item in value:
                self._check_json(item)
        elif value is not None and type(value) not in (str, int, float, bool):
            raise DomainError("历史记录或备份含非 JSON 值")

    def _task_id(self, task: dict) -> str:
        if not isinstance(task, dict) or not _label(task.get("taskId")):
            raise DomainError("历史记录或备份中的 taskId 无效")
        owner = task.get("userId", self._user_id)
        if type(owner) not in (int, str) or str(owner) != str(self._user_id):
            raise DomainError("任务账号与当前账号不符")
        return task["taskId"]

    def _metadata(self, kind: str, identifier: str) -> dict:
        return {
            "schema_version": 1,
            "user_id": self._user_id,
            "api_hash": self._api_hash,
            "id": identifier,
            "created_at": _check_id(identifier, kind),
        }

    def _validate(self, item: dict, kind: str, identifier: str) -> None:
        expected = self._metadata(kind, identifier)
        fields = {"tasks"} if kind == "bk" else {"before", "after", "action", "verified"}
        if not isinstance(item, dict) or item.keys() != expected.keys() | fields:
            raise DomainError("历史记录或备份格式无效")
        for key, value in expected.items():
            if type(item[key]) is not type(value) or item[key] != value:
                raise DomainError("历史记录或备份的版本、账号、API 或 ID 不匹配")
        if kind == "op":
            if not _label(item["action"]) or type(item["verified"]) is not bool:
                raise DomainError("操作类型或核验标志无效")
            task_id = self._task_id(item["after"])
            if item["before"] is not None and self._task_id(item["before"]) != task_id:
                raise DomainError("写入前后 taskId 不一致")
        else:
            tasks = item["tasks"]
            if not isinstance(tasks, list):
                raise DomainError("备份必须是任务列表")
            if len({self._task_id(task) for task in tasks}) != len(tasks):
                raise DomainError("备份包含重复 taskId")
        self._check_json(item)

    def _read(self, fd: int | None, kind: str, identifier: str) -> dict:
        _check_id(identifier, kind)
        if fd is None:
            raise DomainError("未找到指定的历史记录或备份")
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        with os.fdopen(os.open(identifier + ".json", flags, dir_fd=fd), "rb") as stream:
            info = os.fstat(stream.fileno())
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_nlink != 1
                or info.st_uid != os.geteuid()
                or info.st_mode & 0o077
            ):
                raise DomainError("历史记录或备份必须是当前用户的私有普通文件（0600）")
            if info.st_size > _MAX_BYTES:
                raise DomainError("历史记录或备份过大")
            raw = stream.read(_MAX_BYTES + 1)
        item = json.loads(raw.decode("utf-8"))
        # 文件仅由本模块生成。核对规范编码同时拒绝重复 JSON 键和尾随内容。
        if not isinstance(item, dict) or len(raw) > _MAX_BYTES or _encode(item) != raw:
            raise DomainError("历史记录或备份格式损坏")
        checksum = item.pop("sha256", None)
        if checksum != hashlib.sha256(_encode(item)).hexdigest():
            raise DomainError("历史记录或备份校验失败，文件可能已损坏")
        self._validate(item, kind, identifier)
        return item

    def _write(self, fd: int, kind: str, item: dict) -> None:
        identifier = item["id"]
        self._validate(item, kind, identifier)
        content = _encode(item)
        token = self._credentials.token
        if token:
            secret = json.dumps(token, ensure_ascii=False).encode()
            if secret in content or (len(token) >= 16 and secret[1:-1] in content):
                raise DomainError("历史记录或备份含当前登录凭证")
        raw = _encode({**item, "sha256": hashlib.sha256(content).hexdigest()})
        if len(raw) > _MAX_BYTES:
            raise DomainError("历史记录或备份过大")
        temp = f".{secrets.token_hex(16)}.tmp"
        handle = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=fd)
        try:
            with os.fdopen(handle, "wb") as stream:
                os.fchmod(handle, 0o600)
                stream.write(raw)
                stream.flush()
                os.fsync(handle)
            os.replace(temp, identifier + ".json", src_dir_fd=fd, dst_dir_fd=fd)
            os.fsync(fd)
        finally:
            try:
                os.unlink(temp, dir_fd=fd)
            except FileNotFoundError:
                pass

    def _create(self, kind: str, **fields) -> str:
        with self._directory(kind, write=True, create=True) as fd:
            identifier = f"{kind}-{time.time_ns():019d}-{secrets.token_hex(8)}"
            try:
                os.stat(identifier + ".json", dir_fd=fd, follow_symlinks=False)
            except FileNotFoundError:
                pass
            else:
                raise DomainError("历史记录或备份 ID 已存在")
            self._write(fd, kind, {**self._metadata(kind, identifier), **fields})
            return identifier

    def record(self, before: dict | None, after: dict, action: str, *, verified: bool = True) -> str:
        return self._create("op", before=before, after=after, action=action, verified=verified)

    def finalize(self, operation_id: str, after: dict, *, verified: bool) -> None:
        with self._directory("op", write=True) as fd:
            item = self._read(fd, "op", operation_id)
            if item["verified"]:
                raise DomainError("操作已核验，不能再次更新")
            if self._task_id(after) != item["after"]["taskId"]:
                raise DomainError("核验结果与原操作 taskId 不一致")
            self._write(fd, "op", {**item, "after": after, "verified": verified})

    def get(self, operation_id: str) -> dict:
        with self._directory("op") as fd:
            return self._read(fd, "op", operation_id)

    @staticmethod
    def _ids(fd: int | None) -> list[str]:
        if fd is None:
            return []
        return sorted((name[:-5] for name in os.listdir(fd) if name.endswith(".json")), reverse=True)

    def list_entries(self, limit: int = 20, task_id: str | None = None) -> list[dict]:
        if type(limit) is not int or limit < 0 or (task_id is not None and not _label(task_id)):
            raise DomainError("历史记录查询条件无效")
        entries = []
        with self._directory("op") as fd:
            for identifier in self._ids(fd):
                if len(entries) == limit:
                    break
                item = self._read(fd, "op", identifier)
                if task_id is None or item["after"]["taskId"] == task_id:
                    entries.append(item)
        return entries

    def backup(self, tasks: list[dict]) -> str:
        return self._create("bk", tasks=tasks)

    def list_backups(self) -> list[dict]:
        backups = []
        with self._directory("bk") as fd:
            for identifier in self._ids(fd):
                item = self._read(fd, "bk", identifier)
                backups.append(
                    {
                        "id": identifier,
                        "created_at": item["created_at"],
                        "count": len(item["tasks"]),
                    }
                )
        return backups

    def load_backup(self, backup_id: str) -> list[dict]:
        with self._directory("bk") as fd:
            return self._read(fd, "bk", backup_id)["tasks"]
