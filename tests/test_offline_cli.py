"""真实 CLI 与本机授权、缓存的集成测试。仅显式授权和预热可使用模拟 HTTP。"""

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

from todo_cli import cli, credentials, domain, keychain
from todo_cli.cache import SnapshotCache

TOKEN = "fictional-offline-cli-token"
UID = 101
TASK_ID = "tid_101Abc123_1780000000000"
NOW = datetime(2026, 12, 9, 12, tzinfo=ZoneInfo("Asia/Shanghai"))
TASK = {
    "taskId": TASK_ID,
    "userId": UID,
    "taskContent": "整理虚构样本",
    "todoTime": int(NOW.replace(hour=0).timestamp() * 1000),
    "createTime": int(NOW.timestamp() * 1000) - 1000,
    "standbyInt1": 8,
    "standbyStr2": "- [x]校对[end] -- [ ]归档",
    "complete": False,
    "version": 7,
}
CATEGORY = {"categoryId": 8, "categoryName": "演练"}
READS = (
    ("today",),
    ("list",),
    ("show", TASK_ID),
    ("sub", "list", TASK_ID),
    ("review",),
    ("search", "归档"),
    ("cats",),
)


class OfflineCliTest(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        env = {
            "HOME": str(self.home),
            "TODO_CLI_TZ": "Asia/Shanghai",
            "TODO_CLI_USER_ID": str(UID),
            "TODO_CLI_TOKEN": TOKEN,
        }
        self.enterContext(mock.patch.dict(os.environ, env, clear=True))
        self.enterContext(mock.patch.object(credentials, "CREDS_FILE", self.home / "creds.json"))
        self.enterContext(mock.patch.object(credentials, "LOCAL_STORAGE_DIR", self.home / "leveldb"))
        # 默认缓存路径在导入时绑定，单独切换 HOME 不会改变它。
        self.path = path = self.home / ".cache/todo-cli/snapshot.json"

        class TemporaryCache(SnapshotCache):
            def __init__(self, credentials, api_base):
                super().__init__(credentials, api_base, path)

        self.enterContext(mock.patch.object(domain, "SnapshotCache", TemporaryCache))
        clock = self.enterContext(mock.patch.object(cli, "datetime", wraps=datetime))
        clock.now.return_value = NOW
        for target in ("urllib.request.urlopen", "socket.getaddrinfo", "socket.socket.connect"):
            guard = self.enterContext(mock.patch(target, side_effect=AssertionError(target)))
            self.addCleanup(guard.assert_not_called)
        for name in ("load", "save"):
            guard = self.enterContext(
                mock.patch.object(keychain, name, side_effect=AssertionError(name))
            )
            self.addCleanup(guard.assert_not_called)

    def call(self, *args, error=None):
        out, err = io.StringIO(), io.StringIO()
        code = 0
        with redirect_stdout(out), redirect_stderr(err):
            try:
                cli.entrypoint([*args, "--json"])
            except SystemExit as exc:
                code = exc.code
        text = out.getvalue()
        self.assertNotIn(TOKEN, text + err.getvalue())
        expected = 2 if error == "invalid_input" else int(bool(error))
        self.assertEqual(code, expected, (args, text, err.getvalue()))
        data = json.loads(text)
        self.assertEqual(data["command"], args[0])
        self.assertIs(data["ok"], error is None)
        if error:
            self.assertEqual(data["error"]["code"], error)
            self.assertNotIn(TASK["taskContent"], text + err.getvalue())
            self.assertNotIn(CATEGORY["categoryName"], text + err.getvalue())
        return data

    def online(self, *args, endpoints, reject=False):
        replies = {
            "getCurrentVersion": {"maxVersion": 7},
            "syncGetData": {"list": [TASK]},
            "getCategoryList": {"list": [CATEGORY]},
        }
        calls = []

        def respond(request, timeout):
            url = urlsplit(request.full_url)
            query = parse_qs(url.query)
            self.assertEqual(query["userId"], [str(UID)])
            self.assertEqual(query["token"], [TOKEN])
            method = url.path.rsplit("/", 1)[-1]
            calls.append(method)
            body = {"ret": False, "code": 100} if reject else {"ret": True, "data": replies[method]}
            return io.BytesIO(json.dumps(body).encode())

        with mock.patch("urllib.request.urlopen", side_effect=respond):
            data = self.call(*args, error="auth" if reject else None)
        self.assertEqual(calls, endpoints)
        return data

    def enable(self):
        data = self.online("auth", "offline", "--enable", "--yes", endpoints=["getCurrentVersion"])
        self.assertTrue(data["applied"])
        self.assertTrue(data["offline_enabled"])
        self.assertEqual(data["user_id"], UID)

    def warm(self):
        self.online(
            "list", "--refresh", endpoints=["getCurrentVersion", "syncGetData", "getCurrentVersion"]
        )
        self.online("cats", "--refresh", endpoints=["getCategoryList"])
        self.assertTrue(self.path.is_file())

    def files(self):
        return {
            p.relative_to(self.home): (p.stat().st_mtime_ns, p.stat().st_mode, p.read_bytes())
            for p in self.home.rglob("*")
            if p.is_file()
        }

    def blocked(self, error):
        before = self.files()
        with mock.patch.object(SnapshotCache, "read_offline", side_effect=AssertionError("未授权读取")):
            for args in READS:
                with self.subTest(args=args):
                    self.call(*args, "--offline", error=error)
        self.assertEqual(self.files(), before)

    def test_authorized_queries_share_snapshot_without_http_or_writes(self):
        self.enable()
        self.warm()
        before = self.files()
        saved = json.loads(self.path.read_text())["saved_at"]
        for args in (*READS, ("list", "--cat", CATEGORY["categoryName"])):
            with self.subTest(args=args):
                data = self.call(*args, "--offline")
                self.assertTrue(data["offline"])
                self.assertEqual(data["snapshot"]["saved_at"], saved)
                self.assertEqual(data["snapshot"]["server_version"], 7)
                self.assertGreaterEqual(data["snapshot"]["age_seconds"], 0)
                self.assertTrue(any("离线" in warning for warning in data["warnings"]))
                if args[0] == "show":
                    self.assertEqual(data["task"], TASK)
                elif args[0] == "sub":
                    self.assertEqual(data["task_id"], TASK_ID)
                    items = [(i["title"], i["done"]) for i in data["items"]]
                    self.assertEqual(items, [("校对", True), ("归档", False)])
                elif args[0] == "review":
                    self.assertEqual(data["added"], 1)
                elif args[0] == "cats":
                    self.assertEqual(data["categories"], [CATEGORY])
                else:
                    self.assertEqual(data["tasks"], [TASK])
        self.assertEqual(self.files(), before)

    def test_missing_categories_degrade_in_json_and_text_without_refreshing(self):
        self.enable()
        self.warm()
        self.path.with_name("categories.json").unlink()
        before = self.files()
        data = self.call("cats", "--offline")
        self.assertEqual(data["categories"], [])
        self.assertTrue(any("分类" in item for item in data["warnings"]))
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            cli.entrypoint(["today", "--offline"])
        self.assertIn(TASK["taskContent"], out.getvalue())
        self.assertIn("离线", err.getvalue())
        self.assertIn("分类", err.getvalue())
        self.assertEqual(self.files(), before)

    def test_refresh_and_writes_are_rejected_before_execution(self):
        self.enable()
        self.warm()
        source = self.home / "input.json"
        source.write_text('["示例"]', encoding="utf-8")
        before = self.files()
        writes = (
            ("add", "示例"),
            ("done", TASK_ID),
            ("undo", TASK_ID),
            ("update", TASK_ID, "--difficulty", "3"),
            ("rm", TASK_ID, "--force"),
            ("postpone", TASK_ID, "--days", "1"),
            ("sub", "add", TASK_ID, "示例"),
            ("import", str(source), "--yes"),
            ("backup", "create"),
            ("restore", "fake-backup", "--yes"),
            ("revert", "fake-operation", "--yes"),
        )
        for args in READS:
            with self.subTest(args=args):
                self.call(*args, "--offline", "--refresh", error="invalid_input")
        for args in writes:
            with self.subTest(args=args):
                data = self.call(*args, "--offline", error="invalid_input")
                self.assertIn("--offline", data["error"]["message"])
        self.assertEqual(self.files(), before)

    def test_missing_snapshot_never_falls_back_to_http(self):
        self.enable()
        self.assertFalse(self.path.exists())
        for args in READS:
            with self.subTest(args=args):
                self.call(*args, "--offline", error="offline_cache")
        self.assertFalse(self.path.exists())

    def test_cache_and_preview_do_not_grant_access(self):
        self.warm()
        self.call("auth", "offline", "--enable", error="invalid_input")
        preview = self.call("auth", "offline", "--enable", "--dry-run")
        self.assertFalse(preview["applied"])
        self.blocked("credentials")

    def test_failed_verification_does_not_grant_access(self):
        self.warm()
        self.online(
            "auth", "offline", "--enable", "--yes", endpoints=["getCurrentVersion"], reject=True
        )
        self.blocked("credentials")

    def test_account_change_token_rotation_and_missing_credentials(self):
        self.enable()
        self.warm()
        with mock.patch.dict(os.environ, TODO_CLI_USER_ID="102"):
            self.blocked("conflict")
        with mock.patch.dict(os.environ, TODO_CLI_TOKEN=TOKEN + "-rotated"):
            self.blocked("credentials")
        del os.environ["TODO_CLI_TOKEN"], os.environ["TODO_CLI_USER_ID"]
        self.blocked("credentials")

    def test_disable_and_logout_block_existing_cache(self):
        self.enable()
        self.warm()
        for args in (("auth", "offline", "--disable"), ("auth", "logout")):
            with self.subTest(args=args):
                self.call("today", "--offline")
                data = self.call(*args, "--yes")
                self.assertTrue(data["applied"])
                self.assertFalse(data["offline_enabled"])
                self.assertEqual(data["disabled"], args[1] == "logout")
                self.assertTrue(self.path.exists())
                self.blocked("credentials")
                if args[1] == "offline":
                    self.enable()
        self.call("auth", "offline", "--enable", "--yes", error="credentials")
