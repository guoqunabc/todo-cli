"""Completed additions and imports against the in-memory HTTP contract."""

import io
import json
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch
from urllib.parse import urlsplit

from tests import test_cli_contract as contract
from todo_cli import cli, writes
from todo_cli.changes import create


class CompleteImportTest(unittest.TestCase):
    setUp = contract.OfflineContract.setUp
    call = contract.OfflineContract.call
    drop_completion = False

    def response(self, req, timeout):
        response = contract.OfflineContract.response(self, req, timeout)
        if self.drop_completion and urlsplit(req.full_url).path.endswith("/syncPushData"):
            for task in self.tasks.values():
                task.pop("complete", None)
        return response

    def import_rows(self, rows, *args, exit_code=0):
        with patch("sys.stdin", io.StringIO(json.dumps(rows))):
            return self.call("import", "-", *args, exit_code=exit_code)

    def test_offline_add_preview_and_single_push(self):
        args = ["add", "整理资料", "--complete", "--due", "2030-05-20"]
        with patch.object(cli, "get_service", side_effect=AssertionError("离线预览")):
            preview = self.call(*args, "--dry-run")["results"][0]
            with redirect_stdout(io.StringIO()) as text:
                cli.entrypoint([*args, "--dry-run"])
        self.assertIn("已完成: 是", text.getvalue())
        self.assertEqual(preview["changes"]["complete"], {"before": None, "after": True})
        self.assertEqual(self.calls, [])
        result = self.call(*args)
        self.assertEqual(result["changes"], preview["changes"])
        self.assertIs(result["verified"], True)
        self.assertIs(self.tasks[result["task_id"]]["complete"], True)
        self.assertEqual(self.calls.count("syncPushData"), 1)

    def test_mixed_import_preview_and_readback(self):
        rows = [{"content": "归档", "complete": True}, {"content": "跟进", "complete": False}, "复盘"]
        preview = self.import_rows(rows, "--dry-run")
        self.assertEqual(self.calls, [])
        result = self.import_rows(rows, "--yes")
        self.assertEqual(result["verified_count"], 3)
        for plan, row, done in zip(preview["results"], result["results"], (True, False, False)):
            self.assertIs(plan["changes"]["complete"]["after"], done)
            self.assertEqual(plan["changes"], row["changes"])
            self.assertIs(self.tasks[row["task_id"]]["complete"], done)

    def test_invalid_completion_rejects_entire_import(self):
        for value in (0, 1, 1.0, None, "true", "false", [], {}):
            with self.subTest(value=value):
                rows = ["合法任务", {"content": "错误任务", "complete": value}]
                result = self.import_rows(rows, "--yes", exit_code=2)
                self.assertEqual(result["error"]["code"], "invalid_input")
                self.assertIn("第 2 项 complete", result["error"]["message"])
        self.assertEqual(self.calls, [])

    def test_missing_completion_stops_batch_without_replay(self):
        self.drop_completion = True
        result = self.import_rows([{"content": "归档", "complete": True}, "复盘"], "--yes", exit_code=1)
        self.assertEqual(result["error"]["code"], "verification_failed")
        self.assertEqual(result["results"][1]["status"], "skipped")
        self.assertEqual(self.calls.count("syncPushData"), 1)

    def test_readback_respects_legacy_integer_switches(self):
        for done in (False, True):
            plan = create("test-id", 100, {"taskContent": "核对", "complete": done})
            self.assertTrue(plan.verify([dict(plan.task, complete=int(done))]))
            for wrong in (not done, float(done), str(done), None):
                self.assertFalse(plan.verify([dict(plan.task, complete=wrong)]))

    def test_reimport_completed_conflicts_but_new_todo_is_allowed(self):
        rows = [{"content": "Report", "complete": True, "due": "2030-05-20"}]
        self.import_rows(rows, "--check-duplicate", "--yes")
        rows[0]["content"] = " report "
        conflict = self.import_rows(rows, "--check-duplicate", "--yes", exit_code=1)
        self.assertEqual(conflict["error"]["code"], "conflict")
        self.assertEqual(self.calls.count("syncPushData"), 1)
        self.call("add", "report", "--due", "2030-05-21", "--complete", "--check-duplicate", "--dry-run")
        todo = self.call("add", "report", "--due", "2030-05-20", "--check-duplicate")
        self.assertIs(self.tasks[todo["task_id"]]["complete"], False)

    def test_completed_duplicate_appears_after_preflight(self):
        additions = writes.additions

        def concurrent_add(args, service):
            plans = additions(args, service)
            self.version += 1
            self.tasks["other"] = dict(
                plans[0].task, taskId="other", version=self.version, status="sync"
            )
            return plans

        with patch.object(writes, "additions", concurrent_add):
            rows = [{"content": "归档", "complete": True}]
            result = self.import_rows(rows, "--check-duplicate", "--yes", exit_code=1)
        self.assertEqual(result["error"]["code"], "conflict")
        self.assertNotIn("syncPushData", self.calls)

    def test_completed_checks_active_and_same_batch_but_not_deleted(self):
        row = {"content": "归档", "complete": True}
        for rows in ([row, row], [row, "归档"], ["归档", row]):
            self.import_rows(rows, "--check-duplicate", "--yes", exit_code=1)
        self.assertNotIn("syncPushData", self.calls)
        key = self.call("add", "归档")["task_id"]
        self.call("add", "归档", "--complete", "--check-duplicate", "--dry-run", exit_code=1)
        self.tasks[key].update(complete=True, delete=True)
        self.version += 1
        self.import_rows([row], "--check-duplicate", "--dry-run")
