"""授权命令集成测试：临时 HOME、虚构账号、模拟钥匙串与 HTTP 边界。"""

from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlsplit

from todo_cli import auth, cli, client, credentials, domain, keychain
from todo_cli.credentials import CredentialError, Credentials
from todo_cli.state_store import PrivateStore


class AuthCliTest(unittest.TestCase):
    ENV = Credentials("fake-env-secret", 41, "测试甲", "env")
    KEY = Credentials("fake-keychain-secret", 41, "测试甲", "keychain")
    OTHER = Credentials("fake-other-secret", 72, "测试乙", "env")

    def setUp(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(mock.patch.object(os, "environ", {"HOME": str(home)}))
        self.use_env(self.ENV)
        self.file = home / ".todo-cli-creds.json"
        self.enterContext(mock.patch.object(credentials, "CREDS_FILE", self.file))
        self.enterContext(mock.patch.object(credentials, "LOCAL_STORAGE_DIR", home / "leveldb"))
        self.legacy = self.enterContext(
            mock.patch.object(
                credentials, "_load_from_leveldb", side_effect=AssertionError("unexpected fallback")
            )
        )
        self.enterContext(mock.patch.object(domain, "SnapshotCache"))
        self.enterContext(mock.patch.object(cli, "_installed_app_version", return_value=None))
        self.save = self.enterContext(mock.patch.object(keychain, "save", autospec=True))
        self.load = self.enterContext(
            mock.patch.object(keychain, "load", autospec=True, return_value=self.KEY)
        )
        self.http = self.enterContext(
            mock.patch("todo_cli.client.urllib.request.urlopen", side_effect=self.respond)
        )
        self.reply = {"ret": True, "data": {"maxVersion": 7}}
        self.store = PrivateStore()
        self.assertEqual(self.store.root, home / ".local/share/todo-cli")
        self.profile_path = self.store.root / "state/active_profile.json"

    def tearDown(self):
        self.legacy.assert_not_called()
        for path in self.store.root.rglob("*"):
            if path.is_file():
                self.assert_redacted(path.read_bytes().decode())

    def use_env(self, creds):
        os.environ.update(
            TODO_CLI_USER_ID=str(creds.user_id),
            TODO_CLI_TOKEN=creds.token,
            TODO_CLI_USER_NAME=creds.user_name,
        )

    def respond(self, request, timeout):
        url = urlsplit(request.full_url)
        self.assertEqual(url.path, "/todoList/getCurrentVersion")
        self.assertEqual(request.get_method(), "POST")
        query = parse_qs(url.query)
        self.requested = (int(query["userId"][0]), query["token"][0])
        return io.BytesIO(json.dumps(self.reply).encode())

    def assert_redacted(self, text):
        for creds in (self.ENV, self.KEY, self.OTHER):
            self.assertNotIn(creds.token, text)

    def call(self, *argv, error=None):
        stdout, stderr = io.StringIO(), io.StringIO()
        code = 0
        with redirect_stdout(stdout), redirect_stderr(stderr):
            try:
                cli.entrypoint([*argv, "--json"])
            except SystemExit as exc:
                code = exc.code
        self.assert_redacted(stdout.getvalue() + stderr.getvalue())
        result = json.loads(stdout.getvalue())
        self.assertEqual(code, 2 if error == "invalid_input" else int(error is not None), result)
        self.assertIs(result["ok"], error is None)
        self.assertEqual(result["command"], argv[0])
        if error:
            self.assertEqual(result["error"]["code"], error)
        return result

    def bind(self, source="env", **kwargs):
        self.store.write("active_profile", auth.binding(41, source, **kwargs))
        return self.profile_path.read_bytes()

    def test_requires_confirmation_and_rejects_ambiguous_options(self):
        for args in [
            ("configure",),
            ("recover",),
            ("logout",),
            ("recover", "--yes"),
            ("configure", "--replace", "--yes"),
            ("configure", "--switch", "--yes"),
            ("configure", "--yes", "--dry-run"),
            ("recover", "--user-id", "0", "--yes"),
        ]:
            with self.subTest(args=args):
                self.call("auth", *args, error="invalid_input")
        self.assertIsNone(auth.profile())
        self.http.assert_not_called()
        self.save.assert_not_called()
        self.load.assert_not_called()

    def test_previews_neither_verify_nor_write(self):
        before = self.bind(offline=self.ENV.token_fingerprint)
        for action, flags in [("configure", ["--keychain"]), ("recover", []), ("logout", [])]:
            with self.subTest(action=action):
                result = self.call("auth", action, *flags, "--dry-run")
                self.assertEqual(result["action"], action)
                self.assertTrue(result["dry_run"])
                self.assertFalse(result["applied"])
                self.assertEqual(result["disabled"], action == "logout")
                self.assertEqual(result["source"], "env" if action == "logout" else "keychain")
                self.assertEqual(self.profile_path.read_bytes(), before)
        self.load.assert_called_once_with(41)
        self.save.assert_not_called()
        self.http.assert_not_called()

    def test_configure_verifies_then_saves_and_checks_readback_before_binding(self):
        self.load.return_value = Credentials(self.ENV.token, 41, self.ENV.user_name, "keychain")
        order = mock.Mock()
        order.attach_mock(self.http, "verify")
        order.attach_mock(self.save, "save")
        order.attach_mock(self.load, "load")
        result = self.call("auth", "configure", "--source", "env", "--keychain", "--yes")
        self.assertTrue(result["applied"])
        self.assertEqual([call[0] for call in order.mock_calls], ["verify", "save", "load"])
        self.assertEqual(self.requested, (41, self.ENV.token))
        self.save.assert_called_once_with(self.ENV, replace=False)
        self.load.assert_called_once_with(41)
        self.assertEqual(auth.profile(), auth.binding(41, "keychain"))
        self.assertFalse(self.file.exists())
        self.call("auth", "configure", "--replace", "--keychain", "--yes")
        self.save.assert_called_with(self.ENV, replace=True)

    def test_explicit_file_source_ignores_env_and_never_falls_back_on_corruption(self):
        self.use_env(self.OTHER)
        self.file.write_text(json.dumps({"userId": 41, "token": self.ENV.token}))
        self.file.chmod(0o600)
        original = self.file.read_bytes()
        self.call("auth", "configure", "--source", "creds_file", "--yes")
        self.assertEqual(self.requested, (41, self.ENV.token))
        self.assertEqual(self.file.read_bytes(), original)
        self.assertEqual(self.call("whoami")["source"], "creds_file")
        before = self.profile_path.read_bytes()
        self.file.write_text("{broken")
        self.call("auth", "verify", error="credentials")
        self.assertEqual(self.profile_path.read_bytes(), before)
        self.assertEqual(self.http.call_count, 1)

    def test_first_success_pins_account_but_local_inspection_and_failure_do_not(self):
        self.call("whoami")
        self.call("auth", "status")
        self.http.assert_not_called()
        self.assertIsNone(auth.profile())
        self.reply = {"ret": False, "code": 100, "msg": self.ENV.token}
        self.call("auth", "verify", error="auth")
        self.assertIsNone(auth.profile())
        self.reply = {"ret": True, "data": {"maxVersion": 8, "userId": "41"}}
        self.assertTrue(self.call("auth", "verify")["authenticated"])
        self.assertEqual(auth.profile(), auth.binding(41, "auto"))
        self.use_env(self.OTHER)
        self.call("auth", "verify", error="conflict")
        self.assertEqual(self.http.call_count, 2)
        self.assertEqual(auth.profile(), auth.binding(41, "auto"))

    def test_switch_requires_flag_and_matching_target_and_clears_offline_grant(self):
        before = self.bind(offline=self.ENV.token_fingerprint)
        self.use_env(self.OTHER)
        for flags in [[], ["--user-id", "72"], ["--switch", "--user-id", "41"]]:
            with self.subTest(flags=flags):
                self.call("auth", "configure", "--keychain", *flags, "--yes", error="conflict")
                self.assertEqual(self.profile_path.read_bytes(), before)
        self.http.assert_not_called()
        self.save.assert_not_called()
        self.call("auth", "configure", "--switch", "--user-id", "72", "--source", "env", "--yes")
        self.assertEqual(self.requested, (72, self.OTHER.token))
        self.assertEqual(auth.profile(), auth.binding(72, "env"))

    def test_expected_account_blocks_even_explicit_selection(self):
        os.environ["TODO_CLI_EXPECT_USER_ID"] = "72"
        self.call(
            "auth", "configure", "--switch", "--user-id", "41", "--keychain", "--yes", error="conflict"
        )
        self.call("auth", "recover", "--user-id", "41", "--yes", error="conflict")
        self.call("whoami", error="conflict")
        self.assertIsNone(auth.profile())
        self.http.assert_not_called()
        self.save.assert_not_called()

    def test_failed_verification_cannot_create_or_switch_a_binding(self):
        self.reply = {"ret": True, "data": {"maxVersion": 7, "userId": 72}}
        self.call("auth", "configure", "--keychain", "--yes", error="protocol")
        self.assertIsNone(auth.profile())
        before = self.bind(offline=self.ENV.token_fingerprint)
        self.use_env(self.OTHER)
        self.reply = {"ret": False, "code": 100, "msg": self.OTHER.token}
        self.call(
            "auth", "configure", "--switch", "--user-id", "72", "--keychain", "--yes", error="auth"
        )
        self.assertEqual(self.profile_path.read_bytes(), before)
        self.save.assert_not_called()
        self.load.assert_not_called()

    def test_failed_save_or_invalid_readback_never_selects_keychain(self):
        before = self.bind(offline=self.ENV.token_fingerprint)
        args = ("auth", "configure", "--keychain", "--yes")
        self.save.side_effect = CredentialError("已存在")
        self.call(*args, error="credentials")
        self.load.assert_not_called()
        self.assertEqual(self.profile_path.read_bytes(), before)
        self.save.side_effect = None
        for invalid in (
            self.KEY,
            self.ENV,
            Credentials(self.ENV.token, 72, source="keychain"),
            CredentialError("锁定"),
        ):
            with self.subTest(invalid=invalid):
                self.load.side_effect = [invalid]
                self.call(*args, error="credentials")
                self.assertEqual(self.profile_path.read_bytes(), before)

    def test_verified_first_configure_does_not_auto_bind_if_profile_write_fails(self):
        self.load.return_value = Credentials(self.ENV.token, 41, source="keychain")
        with mock.patch.object(PrivateStore, "write", side_effect=OSError("模拟写入失败")) as write:
            self.call("auth", "configure", "--keychain", "--yes", error="io")
        self.assertEqual(self.http.call_count, 1)
        self.save.assert_called_once_with(self.ENV, replace=False)
        self.load.assert_called_once_with(41)
        write.assert_called_once_with("active_profile", auth.binding(41, "keychain"))
        self.assertIsNone(auth.profile())

    def test_partial_env_does_not_silently_bind_another_file_account(self):
        self.file.write_text(json.dumps({"userId": 72, "token": self.OTHER.token}))
        self.file.chmod(0o600)
        del os.environ["TODO_CLI_USER_ID"]
        self.call("auth", "configure", "--keychain", "--yes", error="credentials")
        self.assertIsNone(auth.profile())
        self.http.assert_not_called()
        self.save.assert_not_called()

    def test_concurrent_logout_during_verification_wins_before_keychain_save(self):
        self.bind()

        def concurrent_logout(request, timeout):
            self.bind(disabled=True)
            return self.respond(request, timeout)

        self.http.side_effect = concurrent_logout
        self.call("auth", "configure", "--keychain", "--yes", error="conflict")
        self.assertEqual(auth.profile(), auth.binding(41, "env", disabled=True))
        self.save.assert_not_called()

    def test_recover_uses_only_requested_keychain_account_and_blocks_plaintext_export(self):
        self.use_env(self.OTHER)
        self.call("auth", "recover", "--user-id", "41", "--yes")
        self.load.assert_called_once_with(41)
        self.assertEqual(self.requested, (41, self.KEY.token))
        self.assertEqual(auth.profile(), auth.binding(41, "keychain"))
        self.assertEqual(self.call("whoami")["user_id"], 41)
        result = self.call("export-creds")
        self.assertTrue(result["redacted"])
        self.assertNotIn("token", result)
        self.assertEqual(result["token_fingerprint"], self.KEY.token_fingerprint)
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr), self.assertRaises(SystemExit) as error:
            cli.entrypoint(["export-creds"])
        self.assertEqual(error.exception.code, 1)
        self.assertEqual(stdout.getvalue(), "")
        self.assertIn("禁止明文导出", stderr.getvalue())
        self.assert_redacted(stderr.getvalue())
        self.save.assert_not_called()
        self.assertEqual(self.http.call_count, 1)

    def test_invalid_keychain_result_never_falls_back_to_valid_env(self):
        before = self.bind("keychain")
        self.call("auth", "recover", "--user-id", "72", "--yes", error="conflict")
        self.load.assert_not_called()
        for invalid in (
            CredentialError("缺失"),
            CredentialError("锁定"),
            self.ENV,
            Credentials(self.KEY.token, 72, source="keychain"),
        ):
            with self.subTest(invalid=invalid):
                self.load.side_effect = [invalid, invalid]
                self.call("auth", "recover", "--yes", error="credentials")
                self.call("auth", "verify", error="credentials")
                self.assertEqual(self.profile_path.read_bytes(), before)
        self.http.assert_not_called()
        self.save.assert_not_called()

    def test_logout_without_profile_disables_local_resolution_without_verification(self):
        self.call("auth", "logout", "--yes")
        self.assertEqual(auth.profile(), auth.binding(41, "auto", disabled=True))
        self.call("auth", "logout", "--yes")
        self.call("export-creds", error="credentials")
        self.http.assert_not_called()
        self.load.assert_not_called()
        self.save.assert_not_called()

    def test_logout_disables_locally_until_same_account_recovers_successfully(self):
        self.bind("keychain", offline=self.KEY.token_fingerprint)
        self.use_env(self.OTHER)
        self.assertTrue(self.call("auth", "logout", "--yes")["disabled"])
        self.assertEqual(auth.profile(), auth.binding(41, "keychain", disabled=True))
        before = self.profile_path.read_bytes()
        self.call("whoami", error="credentials")
        self.call("auth", "verify", error="credentials")
        self.call("auth", "configure", "--yes", error="conflict")
        self.load.assert_not_called()
        self.http.assert_not_called()
        with mock.patch.object(client.TodoClient, "request", side_effect=client.TransportError("离线")):
            self.call("auth", "recover", "--yes", error="network")
        self.assertEqual(self.profile_path.read_bytes(), before)
        self.reply = {"ret": False, "code": 100}
        self.call("auth", "recover", "--yes", error="auth")
        self.assertEqual(self.profile_path.read_bytes(), before)
        self.reply = {"ret": True, "data": {"maxVersion": 9}}
        self.call("auth", "recover", "--yes")
        self.assertEqual(auth.profile(), auth.binding(41, "keychain"))
        self.assertEqual(self.load.call_args_list, [mock.call(41)] * 3)
        self.save.assert_not_called()

    def test_invalid_profile_schema_or_corrupt_file_blocks_all_changes(self):
        for changes in (
            dict(user_id=True),
            dict(source="invalid"),
            dict(api_base="https://invalid.test"),
            dict(disabled=1),
            dict(offline="invalid"),
            dict(schema=2),
        ):
            with self.subTest(changes=changes):
                self.store.write("active_profile", {**auth.binding(41), **changes})
                before = self.profile_path.read_bytes()
                self.call("auth", "configure", "--yes", error="credentials")
                self.assertEqual(self.profile_path.read_bytes(), before)
        self.profile_path.write_bytes(b"{broken")
        for action in ("configure", "recover", "logout"):
            self.call("auth", action, "--yes", error="domain")
            self.assertEqual(self.profile_path.read_bytes(), b"{broken")
        self.load.assert_not_called()
        self.save.assert_not_called()
        self.http.assert_not_called()
