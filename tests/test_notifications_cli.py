"""Exercise the CLI, HTTP decoder and local journal without contacting external services."""

from __future__ import annotations

import io
import json
import os
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.error import URLError
from urllib.parse import urlsplit

from todo_cli import auth, cli, credentials, keychain
from todo_cli.batch_journal import BatchJournal
from todo_cli.cache import SnapshotCache
from todo_cli.changes import create
from todo_cli.client import API_BASE
from todo_cli.credentials import Credentials


class NotificationsCLI(unittest.TestCase):
    account = Credentials("fake-network-secret-A", 834762519, "mock-private-owner", "env")
    replacement = "fake-network-secret-B"
    task_text = "private-journal-task-canary"

    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    "HOME": str(self.home),
                    "TODO_CLI_USER_ID": str(self.account.user_id),
                    "TODO_CLI_TOKEN": self.account.token,
                    "TODO_CLI_USER_NAME": self.account.user_name,
                },
                clear=True,
            )
        )
        # These paths are captured at import time, before HOME is replaced.
        self.enterContext(patch.object(credentials, "CREDS_FILE", self.home / "creds.json"))
        self.enterContext(patch.object(credentials, "LOCAL_STORAGE_DIR", self.home / "leveldb"))
        self.enterContext(
            patch.object(
                SnapshotCache.__init__, "__defaults__", (self.home / ".cache/todo-cli/snapshot.json",)
            )
        )
        self.enterContext(patch.object(cli, "_installed_app_version", return_value=None))
        self.platform = SimpleNamespace(platform="darwin")
        self.enterContext(patch.object(auth, "sys", self.platform))
        self.blocked = [
            self.enterContext(patch.object(keychain, name, side_effect=AssertionError(name)))
            for name in ("load", "save", "_frameworks")
        ]
        for name in ("socket.getaddrinfo", "socket.socket.connect", "subprocess.Popen"):
            self.blocked.append(self.enterContext(patch(name, side_effect=AssertionError(name))))
        self.desktop = self.enterContext(patch("subprocess.run", autospec=True))
        self.result = "ok"
        self.http = self.enterContext(patch("urllib.request.urlopen", side_effect=self.respond))

    def tearDown(self):
        for guard in self.blocked:
            guard.assert_not_called()

    def respond(self, request, timeout):
        path = urlsplit(request.full_url).path
        data = {
            "/todoList/getCurrentVersion": {"maxVersion": 17},
            "/todoList/syncGetData": {"list": []},
            "/todoList/getCategoryList": {"list": [{"categoryId": 3, "categoryName": "Example"}]},
        }
        self.assertIn(path, data)  # Never allow a cloud write, even to the fake server.
        if self.result == "network":
            raise URLError(request.full_url)
        payload = {
            "auth": {"ret": False, "code": 100, "msg": self.task_text + request.full_url},
            "protocol": {"ret": "false", "code": 100, "msg": self.account.token},
            "ok": {"ret": True, "data": data[path]},
        }[self.result]
        return io.BytesIO(json.dumps(payload).encode())

    def anonymous(self, value):
        text = json.dumps(value, ensure_ascii=False)
        for private in (
            str(self.account.user_id),
            self.account.token_fingerprint,
            Credentials(self.replacement, self.account.user_id).token_fingerprint,
            "user_id",
            "userId",
            "user_name",
            "userName",
            "fingerprint",
            "taskContent",
            "taskId",
        ):
            self.assertNotIn(private, text)

    def call(self, *args, error=None):
        out, err = io.StringIO(), io.StringIO()
        code = 0
        with redirect_stdout(out), redirect_stderr(err):
            try:
                cli.entrypoint([*args, "--json"])
            except SystemExit as exc:
                code = exc.code
        raw = out.getvalue() + err.getvalue()
        for private in (self.account.token, self.replacement, self.account.user_name, self.task_text):
            self.assertNotIn(private, raw)
        self.assertEqual(code, 1 if error else 0, raw)
        result = json.loads(out.getvalue())
        self.assertEqual(result["command"], args[0])
        self.assertIs(result["ok"], error is None)
        if error:
            self.assertEqual(result["error"]["code"], error)
        if args[:2] in (("auth", "events"), ("auth", "verify")) or args[0] == "list":
            self.anonymous(result)
        if "notification" in result:
            self.anonymous(result["notification"])
            self.assertEqual(set(result["notification"]), {"id", "event", "time", "pending_count"})
        return result

    def files(self):
        return {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in self.home.rglob("*") if p.is_file()}

    def test_local_queries_do_not_probe_or_create_state(self):
        status = self.call("auth", "status")
        self.assertIs(status["online_checked"], False)
        self.assertIs(status["account_bound"], False)
        self.assertIsNone(status["first_seen"])
        self.assertIsNone(status["expires_at"])
        self.assertEqual(status["notification_mode"], "local")
        self.assertEqual(self.call("auth", "events")["events"], [])
        self.http.assert_not_called()
        self.desktop.assert_not_called()
        self.assertEqual(list(self.home.iterdir()), [])

    def test_status_does_not_disclose_account_identity(self):
        # Diagnostic metadata may include a short fingerprint, never the raw account ID.
        status = self.call("auth", "status")
        self.assertNotIn(
            str(self.account.user_id), json.dumps(status), "auth status --json exposes the account ID"
        )

    def test_verify_revocation_and_ordinary_recovery_after_token_change(self):
        journal = BatchJournal(self.account, API_BASE)
        plans = [
            create(
                f"tid_{self.account.user_id}{code}_1800000000000",
                self.account.user_id,
                {"taskContent": self.task_text, "todoTime": 1000},
            )
            for code in ("Alpha1", "Bravo2")
        ]
        journal.create(plans, "import")
        verified = self.call("auth", "verify")
        self.assertTrue(verified["authenticated"])
        self.assertEqual(verified["server_version"], 17)
        self.http.assert_called_once()
        self.assertNotIn("notification", verified)
        self.result = "auth"
        failure = self.call("auth", "verify", error="auth")
        self.assertFalse(failure["authenticated"])
        revoked = failure["notification"]
        self.assertEqual(revoked["event"], "auth_revoked")
        self.assertEqual(revoked["pending_count"], 1)  # batches, not tasks
        self.assertNotIn("notification", self.call("list", error="auth"))
        os.environ["TODO_CLI_TOKEN"] = self.replacement
        status = self.call("auth", "status")
        self.assertTrue(status["auth_invalid"])
        self.assertIsNone(status["current_credential"]["last_result"])
        self.result = "ok"
        recovered = self.call("list")["notification"]
        self.assertEqual(recovered["event"], "auth_recovered")
        self.assertEqual(recovered["pending_count"], 1)
        self.assertNotEqual(recovered["id"], revoked["id"])
        self.assertNotIn("notification", self.call("auth", "verify"))
        before = self.files()
        self.http.reset_mock()
        status = self.call("auth", "status")
        self.assertEqual(status["credential_changes"], 1)
        self.assertFalse(status["auth_invalid"])
        self.assertTrue(status["account_bound"])
        self.assertEqual(status["last_failure_kind"], "auth")
        self.assertIsNone(status["current_credential"]["last_failure"])
        self.assertEqual(self.call("auth", "events", "--limit", "1")["events"], [recovered])
        history = self.call("auth", "events")
        self.assertEqual(history["returned"], 2)
        self.assertEqual(history["events"], [recovered, revoked])
        self.assertEqual(self.files(), before)
        self.http.assert_not_called()
        self.desktop.assert_not_called()

    def test_network_and_malformed_response_cannot_change_authorization(self):
        os.environ["TODO_CLI_NOTIFY"] = "macos"
        for error in ("network", "protocol"):
            self.result = error
            self.assertNotIn("notification", self.call("list", error=error))
            self.assertFalse(self.call("auth", "status")["auth_invalid"])
        self.desktop.assert_not_called()
        self.result = "auth"
        revoked = self.call("list", error="auth")["notification"]
        self.assertEqual(revoked["event"], "auth_revoked")
        for error in ("network", "protocol"):
            self.result = error
            result = self.call("auth", "verify", error=error)
            self.assertNotIn("notification", result)
            status = self.call("auth", "status")
            self.assertEqual(status["last_result"], error)
            self.assertTrue(status["auth_invalid"])
            self.assertTrue(status["current_credential"]["auth_invalid"])
            self.assertEqual(self.call("auth", "events")["events"], [revoked])
        self.desktop.assert_called_once()

    def test_preview_neither_raises_nor_clears_alert(self):
        os.environ["TODO_CLI_NOTIFY"] = "macos"
        self.call("auth", "configure", "--source", "env", "--keychain", "--dry-run")
        self.call("add", "Preview", "--dry-run")
        self.http.assert_not_called()
        self.result = "auth"
        args = ("add", "Preview", "--cat", "Example", "--dry-run")
        self.assertNotIn("notification", self.call(*args, error="auth"))
        self.http.assert_called_once()
        self.desktop.assert_not_called()
        self.assertEqual(list(self.home.iterdir()), [])
        self.call("auth", "verify", error="auth")
        before = self.files()
        self.result = "ok"
        self.assertNotIn("notification", self.call(*args))
        self.assertEqual(before, self.files())
        self.assertTrue(self.call("auth", "status")["auth_invalid"])
        self.desktop.assert_called_once()

    def test_macos_opt_in_deduplicates_and_sanitizes_subprocess(self):
        os.environ["TODO_CLI_NOTIFY"] = "macos"
        self.assertEqual(self.call("auth", "status")["notification_mode"], "macos")
        self.result = "auth"
        self.call("list", error="auth")
        self.assertNotIn("notification", self.call("auth", "verify", error="auth"))
        self.result = "ok"
        self.call("auth", "verify")
        self.assertNotIn("notification", self.call("list"))
        self.assertEqual(self.desktop.call_count, 2)
        for invocation, message in zip(self.desktop.call_args_list, ("失效", "恢复")):
            (argv,) = invocation.args
            self.assertEqual(argv[:2], ["/usr/bin/osascript", "-e"])
            self.assertIn(message, argv[2])
            self.assertIn("0 个", argv[2])
            self.assertEqual(invocation.kwargs["env"], {"PATH": "/usr/bin:/bin"})
            self.assertFalse(invocation.kwargs.get("shell", False))
            self.anonymous(argv)
            for private in (self.account.token, self.account.user_name, self.task_text):
                self.assertNotIn(private, str(invocation))

    def test_notify_is_disabled_for_other_modes_or_platforms(self):
        for platform, mode, result in (("darwin", "off", "auth"), ("linux", "macos", "ok")):
            self.platform.platform = platform
            os.environ["TODO_CLI_NOTIFY"] = mode
            self.result = result
            self.assertEqual(self.call("auth", "status")["notification_mode"], "local")
            self.assertIn("notification", self.call("list", error="auth" if result == "auth" else None))
        self.assertEqual(self.call("auth", "events")["returned"], 2)
        self.desktop.assert_not_called()

    def test_delivery_failure_preserves_command_and_does_not_retry(self):
        os.environ["TODO_CLI_NOTIFY"] = "macos"
        self.desktop.side_effect = subprocess.TimeoutExpired(self.account.token, 3)
        self.result = "auth"
        failed = self.call("list", error="auth")
        self.assertTrue(any("未送达" in w for w in failed["warnings"]))
        self.assertNotIn("notification", self.call("list", error="auth"))
        self.assertEqual(self.call("auth", "events")["events"], [failed["notification"]])
        self.desktop.assert_called_once()
        self.result = "ok"
        self.assertTrue(self.call("auth", "verify")["authenticated"])
        self.assertEqual(self.call("auth", "events")["returned"], 2)
