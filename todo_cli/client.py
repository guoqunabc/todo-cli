"""Todo清单云 API 客户端。读请求可重试，写请求不自动重放。"""

from __future__ import annotations

import json
import math
import sys
import time
import urllib.parse
import urllib.request
from collections.abc import Callable
from email.utils import parsedate_to_datetime
from functools import wraps
from http.client import HTTPException
from urllib.error import HTTPError

from . import network
from .credentials import CredentialError, Credentials
from .errors import DomainError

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


class RateLimitError(ApiError):
    """Explicit 429 rejection. Never enter the automatic transport retry path."""

    def __init__(self, retry_after: int | None = None):
        self.retry_after = retry_after
        wait = f"{retry_after} 秒后" if retry_after is not None else "稍后"
        super().__init__("服务端限流（429）", f"请{wait}再查询。写入结果请先核对，不要直接重发。")


def parse_retry_after(value: object, *, now: float | None = None) -> int | None:
    """Convert delay seconds or an HTTP date; never expose arbitrary header text."""
    if not isinstance(value, str) or not value.isascii() or len(value) > 128:
        return None
    value = value.strip()
    if value.isdecimal():
        seconds = int(value)
        return seconds if seconds < 2**31 else None
    try:
        date = parsedate_to_datetime(value)
        if date.tzinfo is None:
            return None
        return max(0, math.ceil(date.timestamp() - (time.time() if now is None else now)))
    except (ValueError, OverflowError, OSError, TypeError, IndexError):
        return None


def _rate_limit(path, headers):
    # HTTPMessage can carry duplicate headers. Conflicting hints are not a reliable deadline.
    values = [v for k, v in headers.items() if k.lower() == "retry-after"] if headers else []
    seconds = parse_retry_after(values[0]) if len(values) == 1 else None
    network.rate_limited(path, seconds)
    return RateLimitError(seconds)


class AmbiguousWriteError(ApiError):
    """写请求可能已经到达服务端，但客户端没有拿到确定响应。"""


RetryNotifier = Callable[[float, int, int], None]


def _unique_object(pairs: list[tuple[str, object]]) -> dict:
    # Duplicate fields must not turn an ambiguous receipt into a definitive rejection.
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ProtocolError("服务端 JSON 含重复字段")
    return result


def valid_version(value: object) -> bool:
    return type(value) is int and value >= 0


def valid_tasks(tasks: object) -> bool:
    if not isinstance(tasks, list):
        return False
    seen = set()
    for task in tasks:
        task_id = task.get("taskId") if isinstance(task, dict) else None
        if (
            not isinstance(task_id, str)
            or not task_id
            or task_id.strip() != task_id
            or task_id in seen
        ):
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


def check_owners(tasks, user_id):
    for task in tasks:
        owner = task.get("userId", user_id)
        if type(owner) not in (int, str) or str(owner) != str(user_id):
            raise ProtocolError("任务所属账号不匹配，拒绝处理")


def _observed(method):
    """Expose the final outcome of validated endpoints, including errors caught by a caller."""

    @wraps(method)
    def wrapper(self, *args, **kwargs):
        try:
            result = method(self, *args, **kwargs)
        except AuthError:
            self.auth_result = "auth"
            raise
        except RateLimitError:
            # A 429 says nothing about the validity of the current credential.
            self.auth_result = None
            raise
        except (TransportError, AmbiguousWriteError):
            self.auth_result = "network"
            raise
        except ApiError:
            self.auth_result = "protocol"
            raise
        self.auth_result = "ok"
        return result

    return wrapper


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
        self.auth_result = None
        self.before_push = None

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
                with (
                    network.measure(path),
                    urllib.request.urlopen(request, timeout=self.timeout) as response,
                ):
                    raw = response.read()
                try:
                    payload = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object)
                except UnicodeDecodeError as exc:
                    raise ProtocolError("服务端响应不是有效的 UTF-8") from exc
                except (ValueError, RecursionError) as exc:
                    raise ProtocolError("服务端返回非 JSON", "API 可能已经升级") from exc
                return self._unwrap(payload, path, getattr(response, "headers", None))
            except ProtocolError as exc:
                if retryable:
                    raise
                raise AmbiguousWriteError(
                    f"写请求返回了无法确认的响应: {exc}",
                    "CLI 将查询远端状态，不会直接重放请求",
                ) from exc
            except HTTPError as exc:
                exc.close()
                if exc.code == 429:
                    raise _rate_limit(path, exc.headers) from None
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
                with network.measure():
                    self.sleeper(delay)

        raise TransportError(
            f"网络持续失败: {type(last_error).__name__}",
            "检查网络后重试；持续失败可能是服务端故障",
        ) from last_error

    @staticmethod
    def _unwrap(payload: object, path: str, headers=None) -> object:
        if not isinstance(payload, dict) or type(payload.get("ret")) is not bool:
            raise ProtocolError(f"API 响应格式错误: {path}")
        code = payload.get("code")
        if ("code" in payload or not payload["ret"]) and type(code) is not int:
            raise ProtocolError(f"API 响应缺少有效的 code: {path}")
        if payload.get("msg") is not None and not isinstance(payload["msg"], str):
            raise ProtocolError(f"API 响应的 msg 格式错误: {path}")
        if not payload["ret"]:
            if code == 429:
                raise _rate_limit(path, headers)
            if code == 100:
                raise AuthError(
                    "token 已失效（账号在其他设备登出或修改密码）",
                    "运行 todo doctor 检查凭证来源，更新对应来源的凭证",
                )
            raise ApiError(f"服务端拒绝请求 [code={code}]", f"请求路径: {path}")
        if "data" not in payload:
            raise ProtocolError(f"API 响应缺少 data: {path}")
        return payload["data"]

    @_observed
    def get_current_version(self) -> int:
        data = self.request("/todoList/getCurrentVersion", retryable=True)
        if not isinstance(data, dict) or not valid_version(data.get("maxVersion")):
            raise ProtocolError("getCurrentVersion 响应缺少非负整数 maxVersion")
        check_owners([data], self.credentials.user_id)
        return data["maxVersion"]

    @_observed
    def get_tasks(self) -> list[dict]:
        data = self.request(
            "/todoList/syncGetData",
            params={"syncNum": 100000, "isFirst": "true"},
            retryable=True,
        )
        if not isinstance(data, dict) or not valid_tasks(data.get("list")):
            raise ProtocolError("syncGetData 任务列表无效，taskId 必须是唯一非空字符串")
        check_owners(data["list"], self.credentials.user_id)
        return data["list"]

    @_observed
    def get_categories(self) -> list[dict]:
        data = self.request("/todoList/getCategoryList", retryable=True)
        if not isinstance(data, dict) or not valid_categories(data.get("list")):
            raise ProtocolError("getCategoryList 响应的分类列表无效")
        return data["list"]

    @_observed
    def push_tasks(self, tasks: list[dict]) -> list[dict]:
        if not tasks or not valid_tasks(tasks):
            raise ProtocolError("待写入任务无效，taskId 必须是唯一非空字符串")
        check_owners(tasks, self.credentials.user_id)
        if self.before_push:
            try:
                self.before_push()
            except ProtocolError as exc:
                # No request has been sent: an invalid identity check is not an ambiguous push.
                failure = ApiError("提交前账号核验未通过，未发起写请求")
                failure.push_not_sent = True
                raise failure from exc
            except (ApiError, CredentialError, DomainError, OSError, KeyboardInterrupt) as exc:
                # Distinguish a rejected identity probe from an ambiguous write on the wire.
                exc.push_not_sent = True
                raise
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
