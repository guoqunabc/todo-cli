"""只读已保存的私有快照，不保留云端服务或客户端。"""

from __future__ import annotations

import time
from datetime import datetime

from .cache import CATEGORY_CACHE_TTL, SnapshotCache
from .client import valid_categories, valid_tasks, valid_version
from .dates import local_timezone
from .errors import DomainError

_TIME_FIELDS = ("todoTime", "reminderTime", "createTime", "updateTime", "completeTime", "syncTime")


class OfflineCacheError(DomainError):
    """无法安全地使用当前账号的离线快照。"""


def _valid_saved_at(value: object, now: float) -> bool:
    return type(value) in (int, float) and 0 < value <= now


def _same_owner(item: dict, user_id: int) -> bool:
    # 与历史和备份一致，兼容服务端的十进制字符串 ID，拒绝布尔值和浮点数。
    owner = item.get("userId", user_id)
    return type(owner) in (int, str) and str(owner) == str(user_id)


def _valid_snapshot(data: dict, user_id: int, now: float) -> bool:
    if not _valid_saved_at(data.get("saved_at"), now) or not valid_version(data.get("server_version")):
        return False
    if not valid_tasks(data.get("tasks")):
        return False
    zone = local_timezone()
    for task in data["tasks"]:
        if not _same_owner(task, user_id):
            return False
        for key in _TIME_FIELDS:
            value = task.get(key)
            if value is None:  # 未设置日期的任务也可能返回 null。
                continue
            if type(value) is not int or value < 0:
                return False
            try:
                datetime.fromtimestamp(value / 1000, zone)
            except (OverflowError, ValueError, OSError):
                return False
    return True


class OfflineService:
    def __init__(self, service):
        cache = getattr(service, "cache", None)
        if not isinstance(cache, SnapshotCache):
            raise OfflineCacheError("离线缓存不可用")
        self.credentials = cache.credentials
        data = cache.read_offline()
        now = time.time()
        if not data or not _valid_snapshot(data, self.credentials.user_id, now):
            raise OfflineCacheError(
                "当前账号的离线快照缺失、不安全或无效",
                "请检查缓存目录和文件权限，联网后重新获取任务快照",
            )
        self.metadata = {
            "saved_at": data["saved_at"],
            "age_seconds": int(now - data["saved_at"]),
            "server_version": data["server_version"],
        }
        self._tasks = data["tasks"]
        self._cache = cache
        self._api_base = cache.api_base
        self.last_cache_warning: str | None = None

    def snapshot_fetch(self, *, persist: bool = True) -> list[dict]:
        return self._tasks

    def categories(self, refresh: bool = False, persist: bool = True) -> dict[int, dict]:
        # 两个参数仅为兼容查询接口。即使请求刷新也只从本地读取。
        cache = self._cache
        if cache.credentials != self.credentials or cache.api_base != self._api_base:
            raise OfflineCacheError("离线查询期间缓存身份已变化")
        data = cache.read_offline(categories=True)
        now = time.time()
        if (
            not data
            or not _valid_saved_at(data.get("saved_at"), now)
            or not valid_categories(data.get("categories"))
            or not all(_same_owner(c, self.credentials.user_id) for c in data["categories"])
        ):
            self.last_cache_warning = "离线分类缓存缺失或不可用，无法显示分类名称"
            return {}
        self.last_cache_warning = None
        if now - data["saved_at"] >= CATEGORY_CACHE_TTL:
            self.last_cache_warning = "离线分类缓存已过期，分类名称可能已变化"
        return {c["categoryId"]: c for c in data["categories"]}
