"""CLI → service → HTTP envelope → local storage, using an in-memory server."""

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

from todo_cli import cli
from todo_cli.cache import SnapshotCache
from todo_cli.credentials import Credentials
from todo_cli.domain import TodoService


class OfflineContract(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(
            mock.patch.dict(
                os.environ, {"HOME": str(self.home), "TODO_CLI_TZ": "Asia/Shanghai"}, clear=True
            )
        )
        self.creds = Credentials("only-a-test-secret", 100, "Test", "env")
        self.enterContext(mock.patch.object(cli, "load_credentials", return_value=self.creds))
        self.path = self.home / "cache/snapshot.json"

        def factory(creds):
            return TodoService(creds, cache=SnapshotCache(creds, "https://example.test", self.path))

        self.enterContext(mock.patch.object(cli, "TodoService", side_effect=factory))
        self.enterContext(
            mock.patch("todo_cli.client.urllib.request.urlopen", side_effect=self.response)
        )
        self.enterContext(mock.patch.object(cli, "_installed_app_version", return_value="4.1.1"))
        self.calls = []
        self.tasks = {}
        self.version = 10
        self.bad_ack = False

    def response(self, req, timeout):
        method = urlsplit(req.full_url).path.split("/")[-1]
        self.calls.append(method)
        if method == "getCurrentVersion":
            data = {"maxVersion": self.version}
        elif method == "syncGetData":
            data = {"list": list(self.tasks.values())}
        elif method == "getCategoryList":
            data = {"list": [{"categoryId": 12, "categoryName": "学习"}]}
        elif method == "syncPushData":
            [task] = json.loads(parse_qs(req.data.decode())["tasksJson"][0])
            key = task["taskId"]
            self.version += 1
            if task.get("deleting"):
                self.assertIs(task["delete"], True)
                del self.tasks[key]
            else:
                self.tasks[key] = dict(task, version=self.version, status="sync")
            data = {"list": [{"taskId": key, "version": self.version, "succeed": True}]}
            if self.bad_ack:
                return io.BytesIO(b'{"ret":"false"}')
        else:
            self.fail(method)
        return io.BytesIO(json.dumps({"ret": True, "data": data}).encode())

    def call(self, *argv, exit_code=0):
        stdout, stderr = io.StringIO(), io.StringIO()
        code = 0
        with redirect_stdout(stdout), redirect_stderr(stderr):
            try:
                cli.entrypoint([*argv, "--json"])
            except SystemExit as exc:
                code = exc.code
        self.assertEqual(code, exit_code, (argv, stdout.getvalue(), stderr.getvalue()))
        self.assertNotIn(self.creds.token, stdout.getvalue() + stderr.getvalue())
        out = json.loads(stdout.getvalue())
        self.assertEqual(out["ok"], code == 0)
        self.assertEqual(out["command"], argv[0])
        return out

    def test_all_read_endpoints_and_cache(self):
        for cmd in ["doctor", "whoami", "export-creds", "history", "parse"]:
            self.call(cmd, *(["明天下午两点开会"] if cmd == "parse" else []))
        result = self.call("add", "明天下午两点开会", "--cat", "学习")
        self.assertTrue(result["verified"])
        self.assertTrue(result["committed"])
        self.assertEqual(self.call("show", result["task_id"])["task"]["standbyInt1"], 12)
        self.calls.clear()
        for cmd in [
            "list",
            "today",
            "overdue",
            "inbox",
            "tomorrow",
            "week",
            "month",
            "agenda",
            "review",
            "search",
        ]:
            self.call(cmd, *(["开会"] if cmd == "search" else []))
        self.assertEqual(self.calls, ["getCurrentVersion"] * 10)
        self.call("cats")
        self.assertNotIn("getCategoryList", self.calls)
        self.call("cats", "--refresh")
        self.assertEqual(self.calls.count("getCategoryList"), 1)

    def test_validation_and_preview_are_side_effect_free(self):
        for args in [
            ("update", "A", "--due", "tomorrow", "--clear-due"),
            ("rm", "", "-f"),
            ("add", "  "),
            ("update", "a", "--clear-remind", "--remind", "11:00"),
            ("list", "--limit", "-1"),
        ]:
            self.assertEqual(self.call(*args, exit_code=2)["error"]["code"], "invalid_input")
        self.assertEqual(self.calls, [])
        self.call("add", "明天开会", "--cat", "学习", "--dry-run")
        self.call("backup", "--dry-run")
        self.call("postpone", "--overdue", "--to", "tomorrow", "--dry-run")
        self.assertNotIn("syncPushData", self.calls)
        self.assertFalse(list(self.home.rglob("*.json")))

    def test_reconciliation_history_and_restore(self):
        self.bad_ack = True
        result = self.call("add", "买早餐")
        self.assertTrue(result["recovered_from_ambiguous"])
        self.assertEqual(self.calls.count("syncPushData"), 1)
        self.bad_ack = False
        key = result["task_id"]
        b = self.call("backup")["backup_id"]
        edit = self.call("update", key, "--difficulty", "3", "--describe", "测试")
        self.assertEqual(self.call("history", key)["entries"][0]["id"], edit["operation_id"])
        self.assertEqual(self.call("diff", b)["total"], 1)
        self.call("revert", edit["operation_id"], "--yes")
        self.assertEqual(self.tasks[key]["snowAssess"], 0)
        self.assertEqual(self.call("diff", b)["total"], 0)
        self.call("rm", key, "--force")
        self.assertFalse(self.tasks)
        self.call("restore", b, "--yes")
        self.assertNotIn(key, self.tasks)
        self.assertEqual(len(self.tasks), 1)
        self.call("restore", b, "--yes", exit_code=1)
        self.assertEqual(len(self.tasks), 1)

    def test_import_preflight_and_duplicates(self):
        f = self.home / "in.json"
        f.write_text('["买早餐", {"content":"错误", "difficulty":true}]')
        self.call("import", str(f), "--yes", exit_code=2)
        self.assertFalse(self.tasks)
        f.write_text('["买早餐", {"content":"开会", "cat":"学习", "due":"tomorrow"}]')
        self.call("import", str(f), exit_code=2)
        self.assertFalse(self.tasks)
        self.assertEqual(self.call("import", str(f), "--dry-run")["affected"], 2)
        self.assertEqual(self.call("import", str(f), "--yes")["verified_count"], 2)
        self.call("import", str(f), "--yes", "--check-duplicate", exit_code=1)
        self.assertEqual(len(self.tasks), 2)
        self.call("add", "买早餐", "--check-duplicate", exit_code=1)
        self.assertEqual(len(self.tasks), 2)

    def test_sub_and_batch_roundtrip(self):
        keys = [
            self.call("add", title, "--due", "tomorrow", "--remind", "13:20")["task_id"]
            for title in ["开会", "吃饭"]
        ]
        self.call("sub", "add", keys[0], "发会邀")
        self.call("sub", "done", keys[0], "1")
        self.assertTrue(self.call("sub", "list", keys[0])["items"][0]["done"])
        self.assertEqual(self.call("search", "发会邀")["total"], 1)
        self.assertEqual(self.call("postpone", *keys, "--days", "2", "--yes")["verified_count"], 2)
        self.assertEqual(self.call("done", *keys, "--yes")["verified_count"], 2)
        self.assertEqual(self.call("list", "--pending")["total"], 0)
        self.assertEqual(self.call("list", "--completed")["total"], 2)

    def test_pretty_and_json_use_same_plan(self):
        for argv in [["--json", "add", "买早餐", "--dry-run"], ["sub", "--json", "list", "missing"]]:
            stdout = io.StringIO()
            with redirect_stdout(stdout):
                try:
                    cli.entrypoint(argv)
                except SystemExit as exc:
                    self.assertEqual(exc.code, 1)
            self.assertEqual(json.loads(stdout.getvalue())["ok"], argv[0] == "--json")

    def test_version_guard_for_ai_preview(self):
        key = self.call("add", "买早餐")["task_id"]
        preview = self.call("sub", "add", key, "选品牌", "--dry-run")["results"][0]
        version = str(preview["before_version"])
        self.call("update", key, "--describe", "新内容", "--expect-version", version)
        self.assertEqual(
            self.call("sub", "add", key, "选品牌", "--expect-version", version, exit_code=1)["error"][
                "code"
            ],
            "conflict",
        )
        self.assertIsNone(self.tasks[key]["standbyStr2"])

    def test_exact_title_and_blank_search(self):
        self.call("search", "   ", exit_code=2)
        key = self.call("add", "买早餐")["task_id"]
        self.call("add", "买早餐和水果")
        self.assertEqual(self.call("show", "买早餐")["task"]["taskId"], key)

    def test_all_next_week_pairs(self):
        from datetime import datetime, timedelta

        from todo_cli.dates import _parse_chinese_datetime, local_timezone

        monday = datetime(2026, 12, 7, tzinfo=local_timezone())
        for offset in range(7):
            for day, word in enumerate("一二三四五六日"):
                title, due, _ = _parse_chinese_datetime(
                    f"下周{word}写报告", monday + timedelta(days=offset)
                )
                self.assertEqual(title, "写报告")
                self.assertEqual(due, int((monday + timedelta(days=7 + day)).timestamp() * 1000))

    def test_guard_first_item_and_deferred_delete(self):
        key = self.call("add", "联系客户")["task_id"]
        self.call("sub", "add", key, "发材料")
        self.call("sub", "rm", "联系", "1", "--yes", exit_code=2)
        initial = TodoService.snapshot_fetch

        def edit(service):
            self.version += 1
            self.tasks[key].update(version=self.version, taskContent="手机上改过")
            return initial(service)

        with mock.patch.object(TodoService, "snapshot_fetch", edit):
            result = self.call("done", key, "--yes", exit_code=1)
        self.assertEqual(result["error"]["code"], "conflict")
        self.assertFalse(self.tasks[key]["complete"])
        self.tasks[key].update(deleting=True, todoTime=100)
        self.assertEqual(self.call("postpone", "--overdue", "--days", "1", "--dry-run")["affected"], 0)
        self.call("postpone", "--overdue", "--to", "not-a-date", "--dry-run", exit_code=2)
        self.tasks[key].update(deleting=False, todoTime="invalid")
        self.call("postpone", "--overdue", "--days", "1", "--dry-run", exit_code=2)

    def test_guard_corrupt_backups_and_ambiguous_versions(self):
        from todo_cli.errors import ConflictError, InputError
        from todo_cli.recovery import _fields, _guard

        for item in [{"snowAssess": 99}, {"todoTime": 10**100}, {"reminderTime": 10**100}]:
            with self.assertRaises(InputError):
                _fields(dict(item, taskContent="测试"))
        with self.assertRaises(ConflictError):
            _guard({"version": True}, 1)

    def test_race_before_rebuilding_copy(self):
        key = self.call("add", "不可重复")["task_id"]
        op = self.call("rm", key, "--yes")["operation_id"]
        original = TodoService.snapshot_full

        def appear(service, **kw):
            result = original(service, **kw)
            self.tasks["new"] = {"taskId": "new", "taskContent": "不可重复", "todoTime": 0}
            return result

        with mock.patch.object(TodoService, "snapshot_full", appear):
            self.call("revert", op, "--yes", exit_code=1)
        self.assertEqual(list(self.tasks), ["new"])
