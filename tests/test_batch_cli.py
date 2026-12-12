"""批量写命令的离线回归：真实 CLI 和临时历史，远端仅为内存副本。"""

from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from todo_cli import cli, writes
from todo_cli.credentials import Credentials
from todo_cli.domain import MutationOutcome
from todo_cli.errors import (
    MutationRejectedError,
    WriteOutcomeUnknownError,
    WriteVerificationError,
)
from todo_cli.history import HistoryStore

A, B, C = (f"tid_7{code}_1800000000000" for code in ("Alpha1", "Bravo2", "Cedar3"))


def ms(text):
    return int(datetime.fromisoformat(text).replace(tzinfo=timezone.utc).timestamp() * 1000)


def task(key, title, **fields):
    return {
        "taskId": key,
        "taskContent": title,
        "userId": 7,
        "status": "sync",
        "version": 1,
        "delete": False,
        "complete": False,
        "todoTime": 0,
        "reminderTime": 0,
        "standbyStr2": None,
        **fields,
    }


class MemoryService:
    """每次读取都复制任务，确保提交前的快照不随服务器状态改变。"""

    def __init__(self):
        self.credentials = Credentials("fictional-offline-token", 7, source="test")
        self.client = SimpleNamespace(api_base="https://offline.invalid")
        self.last_cache_warning = None
        self.tasks = {
            A: task(A, "方案初稿", todoTime=ms("2027-01-05"), reminderTime=ms("2027-01-04 19:30")),
            B: task(B, "方案审阅", todoTime=ms("2027-01-09")),
            C: task(C, "联系场地"),
        }
        self.reads = []
        self.pushes = []
        self.failures = {}
        self.unverified = set()

    def snapshot_full(self, *, persist=True):
        self.reads.append(("tasks", persist))
        return deepcopy(list(self.tasks.values()))

    snapshot_fetch = snapshot_full

    def categories(self, *, refresh=False, persist=True):
        self.reads.append(("categories", persist))
        return {11: {"categoryId": 11, "categoryName": "模拟分类"}}

    def mutate(self, payload, verify):
        key = payload["taskId"]
        self.pushes.append(deepcopy(payload))
        if key in self.failures:
            raise self.failures[key]
        version = payload["version"] + 1
        if payload["status"] == "delete":
            del self.tasks[key]
        else:
            self.tasks[key] = dict(payload, status="sync", version=version)
        if key in self.unverified:
            return MutationOutcome(key, version, False, warning="模拟核验超时")
        if not verify(self.snapshot_full()):
            raise WriteVerificationError("模拟远端状态不匹配")
        return MutationOutcome(key, version, True)


class BatchCliTest(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.home = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        stack.enter_context(patch.dict(os.environ, {"HOME": str(self.home), "TODO_CLI_TZ": "UTC"}))
        self.service = MemoryService()
        self.tasks = self.service.tasks
        self.history = HistoryStore(
            self.service.credentials, self.service.client.api_base, self.home / "store"
        )
        stack.enter_context(patch.object(cli, "get_service", return_value=self.service))
        stack.enter_context(patch.object(cli, "get_history", return_value=self.history))
        stack.enter_context(
            patch.object(cli, "load_credentials", side_effect=AssertionError("不得读取凭证"))
        )
        self.confirm = stack.enter_context(patch.object(cli, "confirm", return_value=False))
        clock = stack.enter_context(patch.object(writes, "datetime", wraps=datetime))
        clock.now.return_value = datetime(2027, 1, 10, 12, tzinfo=timezone.utc)

    def invoke(self, *args, code=0, structured=True):
        out, err = io.StringIO(), io.StringIO()
        actual = 0
        with redirect_stdout(out), redirect_stderr(err):
            try:
                cli.entrypoint(["--json", *args] if structured else list(args))
            except SystemExit as exc:
                actual = exc.code
        self.assertEqual(actual, code, (args, out.getvalue(), err.getvalue()))
        self.assertEqual(err.getvalue(), "")
        if not structured:
            return out.getvalue()
        result = json.loads(out.getvalue())
        self.assertIs(result["ok"], code == 0)
        self.assertEqual(result["command"], args[0])
        return result

    def assert_no_writes(self):
        self.assertEqual(self.service.pushes, [])
        self.assertEqual(list(self.home.iterdir()), [])

    def test_postpone_days_relative_to_each_due_and_today(self):
        data = self.invoke("postpone", "Alpha1", B, C, "--days", "2", "--yes")
        self.assertEqual([row["task_id"] for row in data["results"]], [A, B, C])
        self.assertEqual(data["verified_count"], 3)
        self.assertEqual(self.tasks[A]["todoTime"], ms("2027-01-07"))
        self.assertEqual(self.tasks[A]["reminderTime"], ms("2027-01-06 19:30"))
        self.assertEqual(self.tasks[B]["todoTime"], ms("2027-01-11"))
        self.assertEqual(self.tasks[C]["todoTime"], ms("2027-01-12"))
        self.assertEqual(set(data["results"][1]["changes"]), {"todoTime"})
        for row in data["results"]:
            entry = self.history.get(row["operation_id"])
            self.assertTrue(entry["verified"])
            self.assertEqual(entry["after"], self.tasks[row["task_id"]])

    def test_postpone_common_target_and_positional_shorthand(self):
        self.invoke("postpone", A, B, "--to", "next-monday", "-y")
        for key in (A, B):
            self.assertEqual(self.tasks[key]["todoTime"], ms("2027-01-11"))
        self.assertEqual(self.tasks[A]["reminderTime"], ms("2027-01-10 19:30"))
        self.invoke("postpone", A, B, "+3", "-y")
        self.assertEqual(self.tasks[A]["reminderTime"], ms("2027-01-13 19:30"))
        self.assertEqual(self.tasks[B]["todoTime"], ms("2027-01-14"))

    def test_overdue_excludes_completed_deleted_undated_and_today(self):
        self.tasks[B]["complete"] = True
        self.tasks["deleted"] = task("deleted", "已移除", delete=True, todoTime=ms("2027-01-01"))
        self.tasks["today"] = task("today", "当日", todoTime=ms("2027-01-10"))
        result = self.invoke("postpone", "--overdue", "--to", "tomorrow", "--yes")
        self.assertEqual([r["task_id"] for r in result["results"]], [A])
        self.assertEqual(self.tasks[A]["todoTime"], ms("2027-01-11"))
        self.assertEqual([p["taskId"] for p in self.service.pushes], [A])

    def test_postpone_validates_entire_batch_before_first_write(self):
        for args in (
            (A, B, "--days", "0"),
            (A, "--days", "1", "--to", "tomorrow"),
            (A, "--overdue", "--days", "1"),
            (A, B, "2027-02-29"),
            ("--days", "1"),
        ):
            with self.subTest(args=args):
                self.invoke("postpone", *args, "--yes", code=2)
        self.tasks[B]["reminderTime"] = "invalid"
        self.invoke("postpone", A, B, "--days", "1", "--yes", code=2)
        self.assert_no_writes()

    def test_subcommands_preserve_multiline_content_and_completion(self):
        self.tasks[A]["standbyStr2"] = "- [X]甲\n  备注"
        for args, expected in (
            (("add", A, "乙"), "- [X]甲\n  备注[end] -- [ ]乙"),
            (("done", A, "2"), "- [X]甲\n  备注[end] -- [x]乙"),
            (("undo", A, "1"), "- [ ]甲\n  备注[end] -- [x]乙"),
            (("rename", A, "2", "新  乙"), "- [ ]甲\n  备注[end] -- [x]新  乙"),
            (("move", A, "2", "1"), "- [x]新  乙[end] -- [ ]甲\n  备注"),
        ):
            with self.subTest(action=args[0]):
                data = self.invoke("sub", *args)
                self.assertEqual(data["changes"]["standbyStr2"]["after"], expected)
                self.assertEqual(self.tasks[A]["standbyStr2"], expected)
                self.assertIs(self.tasks[A]["complete"], False)
        listed = self.invoke("sub", "list", "Alpha1")
        self.assertEqual(
            listed["items"],
            [
                {"index": 1, "title": "新  乙", "done": True},
                {"index": 2, "title": "甲\n  备注", "done": False},
            ],
        )
        self.invoke("sub", "rm", A, "1", code=2)
        self.invoke("sub", "rm", A, "1", "--yes")
        self.assertEqual(self.tasks[A]["standbyStr2"], "- [ ]甲\n  备注")
        self.assertEqual(len(self.service.pushes), 6)

    def test_sub_invalid_input_or_unknown_format_never_overwrites(self):
        self.tasks[A]["standbyStr2"] = "- [ ]甲"
        self.tasks[B]["standbyStr2"] = "不认识的前缀 - [ ]原内容"
        for args in (
            ("done", A, "0"),
            ("undo", A, "2"),
            ("move", A, "1", "3"),
            ("rename", A, "1", "甲[end] -- [ ]伪造"),
            ("add", B, "乙"),
        ):
            with self.subTest(args=args):
                self.invoke("sub", *args, "--yes", code=2)
        self.assert_no_writes()

    def test_preview_never_persists_snapshot_categories_history_or_changes(self):
        before = deepcopy(self.tasks)
        commands = (
            ("postpone", A, B, "--days", "1"),
            ("sub", "add", A, "准备"),
            ("update", A, "--cat", "模拟分类"),
            ("rm", A, B),
            ("done", A, C),
        )
        for args in commands:
            with self.subTest(args=args):
                result = self.invoke(*args, "--dry-run")
                self.assertTrue(result["dry_run"])
                self.assertFalse(result["committed"])
                self.assertGreater(result["affected"], 0)
                for row in result["results"]:
                    self.assertEqual(row["status"], "preview")
                    self.assertTrue(row["changes"])
        self.assertIn(("categories", False), self.service.reads)
        self.assertIn(("tasks", False), self.service.reads)
        self.assertFalse(any(persist for _, persist in self.service.reads))
        self.assertEqual(self.tasks, before)
        self.confirm.assert_not_called()
        self.assert_no_writes()

    def test_update_rejects_conflicting_options_and_implicit_alarm_policy(self):
        due = ("--due", "2027-01-15")
        for flags in (
            (),
            due,
            ("--clear-due",),
            (*due, "--clear-due"),
            ("--cat", "模拟分类", "--clear-cat"),
            ("--remind", "10:00", "--clear-remind"),
            (*due, "--shift-reminder", "--keep-reminder"),
            ("--keep-reminder",),
            (*due, "--shift-reminder", "--remind", "10:30"),
            ("--clear-due", "--shift-reminder"),
        ):
            with self.subTest(flags=flags):
                result = self.invoke("update", A, *flags, code=2)
                self.assertEqual(result["error"]["code"], "invalid_input")
        self.assert_no_writes()

    def test_update_reminder_policies(self):
        self.invoke("update", A, "--due", "2027-01-10", "--shift-reminder")
        self.assertEqual(self.tasks[A]["reminderTime"], ms("2027-01-09 19:30"))
        self.invoke("update", A, "--due", "2027-01-15", "--keep-reminder")
        self.assertEqual(self.tasks[A]["reminderTime"], ms("2027-01-09 19:30"))
        self.invoke("update", A, "--due", "2027-01-16", "--remind", "12:34")
        self.assertEqual(self.tasks[A]["reminderTime"], ms("2027-01-16 12:34"))
        self.invoke("update", A, "--clear-due", "--clear-remind")
        self.assertEqual((self.tasks[A]["todoTime"], self.tasks[A]["reminderTime"]), (0, 0))

    def test_done_undo_rm_skip_noops_and_use_delete_protocol(self):
        self.tasks[B]["complete"] = True
        data = self.invoke("done", A, B, "-y")
        self.assertEqual([r["status"] for r in data["results"]], ["verified", "unchanged"])
        self.assertIs(self.tasks[A]["complete"], True)
        self.invoke("undo", "Bravo2", "Alpha1", "-y")
        for key in (A, B):
            self.assertIs(self.tasks[key]["complete"], False)
        data = self.invoke("rm", A, "Bravo2", "-f")
        self.assertEqual(data["committed_count"], 2)
        self.assertEqual(list(self.tasks), [C])
        self.assertEqual([p["taskId"] for p in self.service.pushes], [A, B, A, A, B])
        for payload in self.service.pushes[-2:]:
            self.assertEqual(payload["status"], "delete")
            self.assertIs(payload["delete"], True)
            self.assertIs(payload["deleting"], True)

    def test_all_unchanged_requires_neither_confirmation_nor_history(self):
        data = self.invoke("undo", A, B)
        self.assertEqual([r["status"] for r in data["results"]], ["unchanged", "unchanged"])
        self.assertFalse(data["committed"])
        self.confirm.assert_not_called()
        self.assert_no_writes()

    def test_short_code_takes_precedence_over_a_title_mention(self):
        self.tasks[A]["taskContent"] = "复核 Bravo2"
        self.invoke("rm", "Bravo2", "--force")
        self.assertEqual([p["taskId"] for p in self.service.pushes], [B])
        self.assertIn(A, self.tasks)

    def test_json_requires_confirmation_text_cancel_preserves_tasks(self):
        for args in (("done", A, B), ("rm", A), ("postpone", "--overdue", "--days", "2")):
            with self.subTest(args=args):
                self.invoke(*args, code=2)
        self.confirm.assert_not_called()
        text = self.invoke("rm", "联系场地", structured=False)
        self.assertIn(C, text)
        self.confirm.assert_called_once()
        self.assert_no_writes()

    def test_no_accidental_title_deletion_or_duplicate_targets(self):
        for args in (
            ("rm", "初稿", "--force"),
            ("rm", "联系场地", "--yes"),
            ("rm", A, "审阅", "--dry-run"),
            ("done", A, "Alpha1", "--yes"),
        ):
            with self.subTest(args=args):
                self.invoke(*args, code=2)
        ambiguous = self.invoke("done", "方案", "--yes", code=1)
        self.assertEqual(ambiguous["error"]["code"], "ambiguous")
        self.assertEqual({r["task_id"] for r in ambiguous["error"]["candidates"]}, {A, B})
        self.tasks[C]["taskContent"] = "引用 Alpha1"
        self.tasks[A]["delete"] = True
        result = self.invoke("rm", "Alpha1", "-f", code=1)
        self.assertEqual(result["error"]["code"], "not_found")
        self.assert_no_writes()

    def test_failure_keeps_first_commit_and_skips_remaining(self):
        self.service.failures[B] = MutationRejectedError("模拟拒绝")
        data = self.invoke("done", A, B, C, "-y", code=1)
        self.assertEqual(data["error"]["code"], "rejected")
        self.assertEqual([r["status"] for r in data["results"]], ["verified", "failed", "skipped"])
        self.assertEqual((data["committed_count"], data["verified_count"]), (1, 1))
        self.assertEqual([p["taskId"] for p in self.service.pushes], [A, B])
        self.assertEqual([self.tasks[key]["complete"] for key in (A, B, C)], [True, False, False])
        self.assertFalse(self.history.list_entries(task_id=C))

    def test_readback_mismatch_is_committed_but_never_retried(self):
        # 模拟服务端接受修改，但回读时该字段已被其他设备改回。
        original = self.service.snapshot_full

        def readback(**kwargs):
            if self.service.pushes:
                self.tasks[A].update(complete=False, version=3)
            return original(**kwargs)

        with patch.object(self.service, "snapshot_full", side_effect=readback):
            data = self.invoke("done", A, B, "-y", code=1)
        self.assertEqual(data["error"]["code"], "verification_failed")
        self.assertEqual([r["status"] for r in data["results"]], ["mismatch", "skipped"])
        self.assertEqual((data["committed_count"], data["verified_count"]), (1, 0))
        self.assertEqual([p["taskId"] for p in self.service.pushes], [A])
        self.assertFalse(self.tasks[B]["complete"])

    def test_unknown_delete_is_not_replayed_or_counted_as_committed(self):
        self.service.failures[A] = WriteOutcomeUnknownError("模拟响应丢失")
        data = self.invoke("rm", A, B, "-y", code=1)
        self.assertEqual(data["error"]["code"], "write_unknown")
        self.assertEqual([r["status"] for r in data["results"]], ["unknown", "skipped"])
        self.assertIsNone(data["results"][0]["committed"])
        self.assertEqual(data["committed_count"], 0)
        self.assertEqual(len(self.service.pushes), 1)

    def test_unverified_undo_stops_batch_and_warns(self):
        self.tasks[A]["complete"] = self.tasks[B]["complete"] = True
        self.service.unverified.add(A)
        data = self.invoke("undo", A, B, "--yes", code=1)
        self.assertEqual(data["error"]["code"], "verification_pending")
        self.assertEqual([r["status"] for r in data["results"]], ["unverified", "skipped"])
        self.assertEqual((data["committed_count"], data["verified_count"]), (1, 0))
        self.assertIn("模拟核验超时", data["warnings"])
        self.assertTrue(self.tasks[B]["complete"])
        self.assertEqual(len(self.service.pushes), 1)

    def test_concurrent_change_after_confirmation_stops_before_first_write(self):
        def concurrent_edit(prompt):
            self.tasks[A].update(version=2, taskContent="他人更改")
            return True

        self.confirm.side_effect = concurrent_edit
        text = self.invoke("done", A, B, structured=False, code=1)
        self.assertIn(A, text)
        self.assertIn(B, text)
        self.assertEqual(self.tasks[A]["taskContent"], "他人更改")
        self.assert_no_writes()

    def test_concurrent_edit_of_second_task_is_a_conflict_not_an_overwrite(self):
        mutate = self.service.mutate

        def concurrent_edit(payload, verify):
            outcome = mutate(payload, verify)
            self.tasks[B].update(version=4, taskContent="并行修改")
            return outcome

        with patch.object(self.service, "mutate", side_effect=concurrent_edit):
            data = self.invoke("postpone", A, B, C, "--days", "2", "--yes", code=1)
        self.assertEqual(data["error"]["code"], "conflict")
        self.assertEqual([r["status"] for r in data["results"]], ["verified", "failed", "skipped"])
        self.assertEqual(self.tasks[B]["taskContent"], "并行修改")
        self.assertEqual(len(self.service.pushes), 1)
        self.assertFalse(self.history.list_entries(task_id=B))
