"""仅访问 macOS 默认钥匙串中 todo-cli 自有的 Generic Password 项。"""

from __future__ import annotations

import ctypes as ct
import json
import sys
from contextlib import contextmanager
from functools import wraps

from .credentials import CredentialError, Credentials

_SERVICE = b"io.github.guoqunabc.todo-cli.credentials"
_FORMAT = "todo-cli:v1"
_MAX_BYTES = 64 * 1024
_UNLOCKED = 1  # kSecUnlockStateStatus
_DUPLICATE = -25299  # errSecDuplicateItem
_INVALID = "钥匙串凭证格式错误或账号不匹配"


def _frameworks():
    sec = ct.CDLL("/System/Library/Frameworks/Security.framework/Security")
    cf = ct.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
    ptr, size = ct.c_void_p, ct.c_uint32
    out = ct.POINTER(ptr)
    key = [ptr, size, ct.c_char_p, size, ct.c_char_p]
    for fn, args in (
        (sec.SecKeychainCopyDefault, [out]),
        (sec.SecKeychainGetStatus, [ptr, ct.POINTER(size)]),
        (sec.SecKeychainAddGenericPassword, [*key, size, ptr, out]),
        (sec.SecKeychainFindGenericPassword, [*key, ct.POINTER(size), out, out]),
        (sec.SecKeychainItemModifyAttributesAndData, [ptr, ptr, size, ptr]),
        (sec.SecKeychainItemFreeContent, [ptr, ptr]),
    ):
        fn.argtypes = args
        fn.restype = ct.c_int32  # OSStatus
    cf.CFRelease.argtypes = [ptr]
    cf.CFRelease.restype = None
    return sec, cf


def _check(status: int) -> None:
    if status == 0:
        return
    if status == _DUPLICATE:
        raise CredentialError("该账号的钥匙串凭证已存在，未覆盖")
    if status == -25300:
        raise CredentialError("未找到该账号的钥匙串凭证")
    if status in (-128, -25293, -25308, -25315):
        raise CredentialError("钥匙串已锁定、访问被拒绝或已取消")
    raise CredentialError("无法访问 macOS 钥匙串")


@contextmanager
def _access(user_id: int):
    if sys.platform != "darwin":
        raise CredentialError("钥匙串凭证仅支持 macOS")
    if type(user_id) is not int or user_id <= 0:
        raise CredentialError("钥匙串需要明确的正整数用户 ID")
    account = str(user_id).encode("ascii")
    sec, cf = _frameworks()
    # NULL 会扩大查找范围。读写固定使用同一个默认钥匙串引用。
    chain = ct.c_void_p()
    _check(sec.SecKeychainCopyDefault(ct.byref(chain)))
    if not chain:
        raise CredentialError("未找到默认钥匙串")
    try:
        flags = ct.c_uint32()
        _check(sec.SecKeychainGetStatus(chain, ct.byref(flags)))
        if not flags.value & _UNLOCKED:
            raise CredentialError("默认钥匙串已锁定")
        yield sec, cf, (chain, len(_SERVICE), _SERVICE, len(account), account)
    finally:
        cf.CFRelease(chain)


def _sanitize_errors(fn):
    # 在所有上下文管理器退出后处理异常，避免底层参数出现在异常链中。
    @wraps(fn)
    def call(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except CredentialError:
            raise
        except Exception:  # noqa: BLE001 - never propagate keychain details
            failure = CredentialError("无法访问 macOS 钥匙串")
        raise failure

    return call


def _validate(token: str, name: str) -> None:
    if type(token) is not str or not token.strip() or not token.isprintable() or type(name) is not str:
        raise CredentialError(_INVALID)
    try:
        name.encode("utf-8")
        return
    except UnicodeError:
        pass
    raise CredentialError(_INVALID)


def _decode(raw: bytes, user_id: int) -> Credentials:
    try:
        record = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError):
        record = None
    # 固定长度的数组避免 JSON 重复键，格式标识与账号均须匹配。
    if not isinstance(record, list) or len(record) != 4:
        raise CredentialError(_INVALID)
    tag, uid, name, token = record
    if tag != _FORMAT or type(uid) is not int or uid != user_id:
        raise CredentialError(_INVALID)
    _validate(token, name)
    return Credentials(token, uid, name, source="keychain")


@contextmanager
def _existing(sec, cf, key, user_id: int):
    length, data, item = ct.c_uint32(), ct.c_void_p(), ct.c_void_p()
    _check(
        sec.SecKeychainFindGenericPassword(
            *key,
            ct.byref(length),
            ct.byref(data),
            ct.byref(item),
        )
    )
    try:
        try:
            if not item or not data or not 0 < length.value <= _MAX_BYTES:
                raise CredentialError(_INVALID)
            credentials = _decode(ct.string_at(data, length.value), user_id)
        finally:
            if data:
                _check(sec.SecKeychainItemFreeContent(None, data))
        yield item, credentials
    finally:
        if item:
            cf.CFRelease(item)


@_sanitize_errors
def save(credentials: Credentials, *, replace: bool = False) -> None:
    """默认仅新增。明确授权替换时只更新已核对格式和账号的原项。"""
    if not isinstance(credentials, Credentials) or type(replace) is not bool:
        raise CredentialError("钥匙串写入参数无效")
    _validate(credentials.token, credentials.user_name)
    uid = credentials.user_id
    with _access(uid) as (sec, cf, key):
        record = [_FORMAT, uid, credentials.user_name, credentials.token]
        raw = bytearray(json.dumps(record, ensure_ascii=False), "utf-8")
        try:
            if len(raw) > _MAX_BYTES:
                raise CredentialError("钥匙串凭证过长")
            buffer = (ct.c_char * len(raw)).from_buffer(raw)
            status = sec.SecKeychainAddGenericPassword(*key, len(raw), buffer, None)
            if status == _DUPLICATE and replace:
                with _existing(sec, cf, key, uid) as (item, _):
                    _check(sec.SecKeychainItemModifyAttributesAndData(item, None, len(raw), buffer))
            else:
                _check(status)
        finally:
            raw[:] = bytes(len(raw))


@_sanitize_errors
def load(user_id: int) -> Credentials:
    """按明确的用户 ID 读取，失败时不尝试其他账号或来源。"""
    with _access(user_id) as (sec, cf, key), _existing(sec, cf, key, user_id) as (_, credentials):
        return credentials
