"""内存模拟 Security.framework 的 C 接口，不接触系统钥匙串。"""

from __future__ import annotations

import ctypes as ct
import io
import json
import traceback
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

from todo_cli import keychain
from todo_cli.credentials import CredentialError, Credentials


class KeychainTest(unittest.TestCase):
    def setUp(self):
        self.sec = mock.Mock(
            spec=[
                "SecKeychainCopyDefault",
                "SecKeychainGetStatus",
                "SecKeychainAddGenericPassword",
                "SecKeychainFindGenericPassword",
                "SecKeychainItemModifyAttributesAndData",
                "SecKeychainItemFreeContent",
            ]
        )
        self.cf = mock.Mock(spec=["CFRelease"])
        self.dll = self.enterContext(mock.patch.object(ct, "CDLL", side_effect=self._library))
        self.enterContext(mock.patch.object(keychain.sys, "platform", "darwin"))
        self.creds = Credentials("mock-token-α", 42, "测试名字", "env", 123.0)
        self.items = {}
        self.sec.SecKeychainCopyDefault.side_effect = lambda ref: self._out(ref, ct.c_void_p, 10)
        self.sec.SecKeychainGetStatus.side_effect = lambda chain, flags: self._out(
            flags, ct.c_uint32, 7
        )
        self.sec.SecKeychainAddGenericPassword.side_effect = self._add
        self.sec.SecKeychainFindGenericPassword.side_effect = self._find
        self.sec.SecKeychainItemModifyAttributesAndData.side_effect = self._modify
        self.sec.SecKeychainItemFreeContent.return_value = 0

    def _library(self, path):
        return {
            "/System/Library/Frameworks/Security.framework/Security": self.sec,
            "/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation": self.cf,
        }[path]

    @staticmethod
    def _out(ref, kind, value):
        ct.cast(ref, ct.POINTER(kind))[0] = value
        return 0

    def _add(self, chain, slen, service, alen, account, size, data, item):
        key = (chain.value, service[:slen], account[:alen])
        if key in self.items:
            return -25299
        self.items[key] = ct.string_at(data, size)
        return 0

    def _find(self, chain, slen, service, alen, account, size, data, item):
        self.found = (chain.value, service[:slen], account[:alen])
        if self.found not in self.items:
            return -25300
        raw = self.items[self.found]
        self.buffer = ct.create_string_buffer(raw)
        self._out(size, ct.c_uint32, len(raw))
        self._out(data, ct.c_void_p, ct.addressof(self.buffer))
        self._out(item, ct.c_void_p, 20)
        return 0

    def _modify(self, item, attrs, size, data):
        if item.value != 20 or attrs is not None:
            return -50
        self.items[self.found] = ct.string_at(data, size)
        return 0

    def test_round_trip_is_scoped_and_releases_native_resources(self):
        keychain.save(self.creds)
        self.assertEqual(list(self.items), [(10, b"io.github.guoqunabc.todo-cli.credentials", b"42")])
        buffer = self.sec.SecKeychainAddGenericPassword.call_args.args[6]
        self.assertEqual(bytes(buffer), bytes(len(buffer)))
        result = keychain.load(42)
        self.assertEqual(result, Credentials(self.creds.token, 42, "测试名字", "keychain"))
        self.assertNotIn(result.token, repr(result))
        free = self.sec.SecKeychainItemFreeContent
        free.assert_called_once()
        self.assertEqual(free.call_args.args[1].value, ct.addressof(self.buffer))
        self.assertEqual(
            [call.args[0].value for call in self.cf.CFRelease.call_args_list], [10, 20, 10]
        )

    def test_duplicate_does_not_read_or_overwrite_without_consent(self):
        keychain.save(self.creds)
        with self.assertRaisesRegex(CredentialError, "已存在"):
            keychain.save(Credentials("second", 42))
        self.sec.SecKeychainFindGenericPassword.assert_not_called()
        self.sec.SecKeychainItemModifyAttributesAndData.assert_not_called()
        self.assertEqual(keychain.load(42).token, self.creds.token)

    def test_explicit_replace_updates_only_the_matching_reference(self):
        keychain.save(self.creds)
        keychain.save(Credentials("other", 420), replace=True)
        keychain.save(Credentials("second", 42), replace=True)
        self.sec.SecKeychainItemModifyAttributesAndData.assert_called_once()
        self.assertEqual(keychain.load(42), Credentials("second", 42, source="keychain"))
        self.assertEqual(keychain.load(420).token, "other")

    def test_missing_does_not_fall_back_to_other_accounts_or_services(self):
        keychain.save(self.creds)
        self.items[10, b"unrelated", b"43"] = b"unrelated"
        with self.assertRaisesRegex(CredentialError, "未找到"):
            keychain.load(43)
        self.sec.SecKeychainFindGenericPassword.assert_called_once()
        self.sec.SecKeychainItemFreeContent.assert_not_called()

    def test_invalid_parameters_never_open_keychain(self):
        for uid in (False, True, None, 0, -1, "42", 42.0):
            with self.subTest(uid=uid), self.assertRaises(CredentialError):
                keychain.load(uid)
            with self.assertRaises(CredentialError):
                keychain.save(Credentials("mock", uid))
        for creds in (
            None,
            Credentials(" ", 42),
            Credentials(None, 42),
            Credentials("a\0b", 42),
            Credentials("a", 42, 1),
            Credentials("a", 42, "\ud800"),
        ):
            with self.assertRaises(CredentialError):
                keychain.save(creds)
        with self.assertRaises(CredentialError):
            keychain.save(self.creds, replace="false")
        self.dll.assert_not_called()

    def test_non_mac_and_unavailable_framework(self):
        with mock.patch.object(keychain.sys, "platform", "linux"):
            with self.assertRaises(CredentialError):
                keychain.load(42)
            with self.assertRaises(CredentialError):
                keychain.save(self.creds)
        self.dll.assert_not_called()
        self.dll.side_effect = OSError("missing")
        with self.assertRaises(CredentialError):
            keychain.load(42)

    def test_locked_or_null_default_never_searches_or_writes(self):
        self.sec.SecKeychainGetStatus.side_effect = lambda chain, flags: self._out(
            flags, ct.c_uint32, 6
        )
        with self.assertRaisesRegex(CredentialError, "锁定"):
            keychain.load(42)
        with self.assertRaisesRegex(CredentialError, "锁定"):
            keychain.save(self.creds, replace=True)
        self.assertEqual(self.cf.CFRelease.call_count, 2)
        self.sec.SecKeychainCopyDefault.side_effect = lambda ref: 0
        with self.assertRaises(CredentialError):
            keychain.load(42)
        self.sec.SecKeychainFindGenericPassword.assert_not_called()
        self.sec.SecKeychainAddGenericPassword.assert_not_called()

    def test_access_denied_does_not_trigger_replacement_or_retry(self):
        for status in (-128, -25293, -25308, -50):
            self.sec.SecKeychainAddGenericPassword.side_effect = lambda *args: status
            self.sec.SecKeychainFindGenericPassword.side_effect = lambda *args: status
            with self.assertRaises(CredentialError):
                keychain.save(self.creds, replace=True)
            with self.assertRaises(CredentialError):
                keychain.load(42)
        self.assertEqual(self.sec.SecKeychainAddGenericPassword.call_count, 4)
        self.assertEqual(self.sec.SecKeychainFindGenericPassword.call_count, 4)
        self.sec.SecKeychainItemModifyAttributesAndData.assert_not_called()

    def test_corrupt_or_mismatched_item_is_neither_loaded_nor_replaced(self):
        keychain.save(self.creds)
        (key,) = self.items
        tag, uid, name, token = json.loads(self.items[key])
        invalid = [b"", b"\xff", b"{" + token.encode(), b"{}", b"x" * 65537]
        invalid.extend(
            json.dumps(row).encode()
            for row in (
                ["unknown", uid, name, token],
                [tag, 420, name, token],
                [tag, 42.0, name, token],
                [tag, uid, None, token],
                [tag, uid, name, ""],
                [tag, uid, name, 1],
                [tag, uid, name, token, "extra"],
                [tag, uid, "\ud800", token],
            )
        )
        for index, raw in enumerate(invalid):
            self.items[key] = raw
            with self.subTest(index=index), self.assertRaises(CredentialError) as error:
                keychain.load(42)
            self.assertIsNone(error.exception.__context__)
            self.assertNotIn(token, str(error.exception))
            with self.assertRaises(CredentialError):
                keychain.save(self.creds, replace=True)
        self.sec.SecKeychainItemModifyAttributesAndData.assert_not_called()
        self.assertEqual(self.sec.SecKeychainItemFreeContent.call_count, 2 * len(invalid))
        self.assertEqual(self.cf.CFRelease.call_count, 1 + 4 * len(invalid))

    def test_native_exception_is_sanitized_and_buffers_are_released(self):
        keychain.save(self.creds)
        modify = self.sec.SecKeychainItemModifyAttributesAndData
        modify.side_effect = OSError(self.creds.token)
        output = io.StringIO()
        with redirect_stdout(output), redirect_stderr(output):
            try:
                keychain.save(self.creds, replace=True)
            except CredentialError as exc:
                self.assertIsNone(exc.__context__)
                self.assertNotIn(self.creds.token, traceback.format_exc())
            else:
                self.fail("expected CredentialError")
        self.assertEqual(output.getvalue(), "")
        buffer = modify.call_args.args[3]
        self.assertEqual(bytes(buffer), bytes(len(buffer)))
        self.assertEqual(self.cf.CFRelease.call_count, 3)
        self.sec.SecKeychainItemFreeContent.assert_called_once()
