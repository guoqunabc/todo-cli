"""Todo清单云 API 客户端。读请求可重试，写请求不自动重放。"""

from __future__ import annotations

import json
import sys
import time
import urllib.parse
import urllib.request
from collections.abc import Callable
from http.client import HTTPException
from urllib.error import HTTPError

from .credentials import Credentials

API_BASE = "https://www.evestudio.cn"
APP_VERSION_CODE = "311002"
APP_PACKAGE = "com.eve.todolist"
APP_NAME = "Todo清单"


class ApiError(RuntimeError):
    def __init__(self, message: str, hint: str | None = None):
        super().__init__(message)
        self.hint = hint


class AuthError(ApiError):
    pass


class ProtocolError(ApiError):
    pass


class TransportError(ApiError):
    pass


class AmbiguousWriteError(ApiError):
    """写请求可能已经到达服务端，但客户端没有拿到确定响应。"""


RetryNotifier = Callable[[float, int, int], None]


def valid_version(value: object) -> bool:
    return type(value) is int and value >= 0


def valid_tasks(tasks: object) -> bool:
    if not isinstance(tasks, list):
        return False
    seen = set()
    for task in tasks:
        task_id = task.get("taskId") if isinstance(task, dict) else None
        if not isinstance(task_id, str) or not task_id or task_id.strip() != task_id or task_id in seen:
            return False
        seen.add(task_id)
    return True


def valid_categories(categories: object) -> bool:
    if not isinstance(categories, list):
        return False
    seen = set()
    for category in categories:
        category_id = category.get("categoryId") if isinstance(category, dict) else None
        if type(category_id) is not int or category_id in seen:
            return False
        if not isinstance(category.get("categoryName"), str):
            return False
        seen.add(category_id)
    return True


def valid_acks(acks: object, task_ids: set[str]) -> bool:
    if not valid_tasks(acks) or {ack["taskId"] for ack in acks} != task_ids:
        return False
    # 只有明确的 false 代表拒绝。成功确认还必须提供可核验的版本号。
    return all(
        ack.get("succeed") is False
        or (ack.get("succeed") is True and valid_version(ack.get("version")))
        for ack in acks
    )


def _default_retry_notifier(delay: float, attempt: int, maximum: int) -> None:
    sys.stderr.write(f"  ⟳ 网络错误，{delay}s 后重试（{attempt}/{maximum}）...\n")


class TodoClient:
    def __init__(
        self,
        credentials: Credentials,
        api_base: str = API_BASE,
        timeout: float = 30,
        retry_notifier: RetryNotifier | None = _default_retry_notifier,
        sleeper: Callable[[float], None] = time.sleep,
    ):
        self.credentials = credentials
        self.api_base = api_base.rstrip("/")
        self.timeout = timeout
        self.retry_notifier = retry_notifier
        self.sleeper = sleeper

    def request(
        self,
        path: str,
        params: dict | None = None,
        body: dict | None = None,
        *,
        retryable: bool,
        max_attempts: int = 3,
    ) -> object:
        query = {
            "userId": self.credentials.user_id,
            "token": self.credentials.token,
            "versionCode": APP_VERSION_CODE,
            "tdChannelCode": "Mac",
            "packageName": APP_PACKAGE,
            "appName": APP_NAME,
        }
        if params:
            query.update(params)
        url = f"{self.api_base}{path}?{urllib.parse.urlencode(query)}"
        encoded_body = urllib.parse.urlencode(body).encode() if body is not None else b""
        attempts = max(1, max_attempts if retryable else 1)
        last_error: Exception | None = None

        for attempt in range(1, attempts + 1):
            try:
                request = urllib.request.Request(url, data=encoded_body, method="POST")
                with urllib.request.urlopen(request, timeout=self.timeout) as response:
                    raw = response.read()
                try:
                    payload = json.loads(raw.decode("utf-8"))
                except UnicodeDecodeError as exc:
                    raise ProtocolError("服务端响应不是有效的 UTF-8") from exc
                except (ValueError, RecursionError) as exc:
                    raise ProtocolError("服务端返回非 JSON", "API 可能已经升级") from exc
                return self._unwrap(payload, path)
            except ProtocolError as exc:
                if retryable:
                    raise
                raise AmbiguousWriteError(
                    f"写请求返回了无法确认的响应: {exc}",
                    "CLI 将查询远端状态，不会直接重放请求",
                ) from exc
            except HTTPError as exc:
                exc.close()
                if exc.code < 500:
                    raise ApiError(f"HTTP {exc.code} 错误") from exc
                last_error = exc
            except (OSError, HTTPException) as exc:
                last_error = exc

            if not retryable:
                raise AmbiguousWriteError(
                    f"写请求没有取得确定响应: {type(last_error).__name__}",
                    "CLI 将查询远端状态，不会直接重放请求",
                ) from last_error
            if attempt < attempts:
                delay = 0.5 * (2 ** (attempt - 1))
                if self.retry_notifier:
                    self.retry_notifier(delay, attempt, attempts)
                self.sleeper(delay)

        raise TransportError(
            f"网络持续失败: {type(last_error).__name__}",
            "检查网络后重试；持续失败可能是服务端故障",
        ) from last_error

    @staticmethod
    def _unwrap(payload: object, path: str) -> object:
        if not isinstance(payload, dict) or type(payload.get("ret")) is not bool:
            raise ProtocolError(f"API 响应格式错误: {path}")
        code = payload.get("code")
        if ("code" in payload or not payload["ret"]) and type(code) is not int:
            raise ProtocolError(f"API 响应缺少有效的 code: {path}")
        if payload.get("msg") is not None and not isinstance(payload["msg"], str):
            raise ProtocolError(f"API 响应的 msg 格式错误: {path}")
        if not payload["ret"]:
            if code == 100:
                raise AuthError(
                    "token 已失效（账号在其他设备登出或修改密码）",
                    "运行 todo doctor 检查凭证来源，更新对应来源的凭证",
                )
            raise ApiError(f"服务端拒绝请求 [code={code}]", f"请求路径: {path}")
        if "data" not in payload:
            raise ProtocolError(f"API 响应缺少 data: {path}")
        return payload["data"]

    def get_current_version(self) -> int:
        data = self.request("/todoList/getCurrentVersion", retryable=True)
        if not isinstance(data, dict) or not valid_version(data.get("maxVersion")):
            raise ProtocolError("getCurrentVersion 响应缺少非负整数 maxVersion")
        return data["maxVersion"]

    def get_tasks(self) -> list[dict]:
        data = self.request(
            "/todoList/syncGetData",
            params={"syncNum": 100000, "isFirst": "true"},
            retryable=True,
        )
        if not isinstance(data, dict) or not valid_tasks(data.get("list")):
            raise ProtocolError("syncGetData 任务列表无效，taskId 必须是唯一非空字符串")
        return data["list"]

    def get_categories(self) -> list[dict]:
        data = self.request("/todoList/getCategoryList", retryable=True)
        if not isinstance(data, dict) or not valid_categories(data.get("list")):
            raise ProtocolError("getCategoryList 响应的分类列表无效")
        return data["list"]

    def push_tasks(self, tasks: list[dict]) -> list[dict]:
        if not tasks or not valid_tasks(tasks):
            raise ProtocolError("待写入任务无效，taskId 必须是唯一非空字符串")
        payload = []
        for task in tasks:
            payload.append(
                {
                    key: value
                    for key, value in task.items()
                    if key not in ("scheduleJobReminder", "id", "syncTime")
                }
            )
        data = self.request(
            "/todoList/syncPushData",
            body={"tasksJson": json.dumps(payload, ensure_ascii=False)},
            retryable=False,
        )
        task_ids = {task["taskId"] for task in tasks}
        if not isinstance(data, dict) or not valid_acks(data.get("list"), task_ids):
            raise AmbiguousWriteError(
                "syncPushData 返回了畸形确认列表",
                "CLI 将查询远端状态，不会直接重放请求",
            )
        return data["list"]
