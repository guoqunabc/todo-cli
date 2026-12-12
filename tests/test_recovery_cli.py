"""恢复命令端到端回归：真实解析器、历史文件与核验回调，云端仅为内存字典。"""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from todo_cli import cli
from todo_cli.credentials import Credentials
from todo_cli.domain import MutationOutcome
from todo_cli.errors import WriteVerificationError
from todo_cli.history import HistoryStore

A = "tid_7Abc123_1700000000000"
B = "tid_7Def456_1700000000001"
C = "tid_7Ghi789_1700000000002"


def task(key=A, title="写周报", **fields):
    return {
        "taskId": key,
        "userId": 7,
        "taskContent": title,
        "version": 4,
        "status": "sync",
        "complete": False,
        "delete": False,
        "todoTime": 0,
        "taskDescribe": "",
        **fields,
    }


class MemoryService:
    """保存提交时已存在的历史记录，模拟云端分配版本及删除后不再返回任务。"""

    def __init__(self, root):
        self.credentials = Credentials("offline-recovery-test", 7)
        self.client = SimpleNamespace(api_base="https://offline.invalid")
        self.store = HistoryStore(self.credentials, self.client.api_base, root)
        self.last_cache_warning = None
        self.live = {}
        self.reads = []
        self.submissions = []
        self.pending = []
        self.refresh = True
        self.version = 100

    def snapshot_full(self, *, persist=True):
        self.reads.append(persist)
        return deepcopy(list(self.live.values()))

    def mutate(self, change, verify):
        key = change["taskId"]
        self.pending.append(self.store.list_entries(limit=1, task_id=key)[0])
        self.submissions.append(deepcopy(change))
        self.version += 1
        if change["status"] == "delete":
            if change.get("delete") is not True or change.get("deleting") is not True:
                raise AssertionError("删除缺少软删除标志")
            del self.live[key]
        else:
            if (change["status"] == "add") != (key not in self.live):
                raise AssertionError("新增和更新的目标状态不匹配")
            self.live[key] = dict(deepcopy(change), version=self.version, status="sync")
        if not self.refresh:
            return MutationOutcome(key, self.version, False, warning="模拟刷新失败")
        if not verify(self.snapshot_full()):
            raise WriteVerificationError("模拟云端状态与预期不一致")
        return MutationOutcome(key, self.version, True)


class RecoveryCliTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "history-root"
        self.service = MemoryService(self.root)
        self.store = self.service.store
        for guard in (
            patch.object(cli, "load_credentials", side_effect=AssertionError("禁止读取凭证")),
            patch.object(cli, "get_service", return_value=self.service),
            patch.object(cli, "get_history", return_value=self.store),
            patch("builtins.input", side_effect=AssertionError("不应请求交互输入")),
        ):
            guard.start()
            self.addCleanup(guard.stop)

    def invoke(self, *args, error=None):
        stdout, stderr = io.StringIO(), io.StringIO()
        code = 0
        with redirect_stdout(stdout), redirect_stderr(stderr):
            try:
                cli.entrypoint([*args, "--json"])
            except SystemExit as exc:
                code = exc.code
        self.assertEqual(stderr.getvalue(), "")
        data = json.loads(stdout.getvalue())
        self.assertEqual(data["command"], args[0])
        self.assertEqual(code, {None: 0, "invalid_input": 2}.get(error, 1), data)
        self.assertIs(data["ok"], error is None, data)
        if error:
            self.assertEqual(data["error"]["code"], error, data)
        return data

    def files(self):
        return {p: p.read_bytes() if p.is_file() else None for p in self.root.rglob("*")}

    def test_backup_create_list_and_history_are_local_reads(self):
        self.service.live = {A: task(), B: task(B, "已删除", delete=True)}
        self.assertEqual(self.invoke("backup", "list")["total"], 0)
        first = self.invoke("backup")
        self.assertEqual(first["total"], 2)
        self.assertEqual(self.store.load_backup(first["backup_id"]), list(self.service.live.values()))
        self.service.live.clear()
        second = self.invoke("backup", "create")
        self.service.reads.clear()
        listing = self.invoke("backup", "list")
        self.assertEqual(listing["total"], 2)
        self.assertEqual(
            [(b["id"], b["count"]) for b in listing["backups"]],
            [(second["backup_id"], 0), (first["backup_id"], 2)],
        )
        self.assertEqual(self.invoke("history")["entries"], [])
        self.assertEqual(self.service.reads, [])
        self.assertEqual(self.service.submissions, [])

    def test_diff_editable_fields_missing_remote_only_and_task_selection(self):
        backup = self.store.backup([task(), task(B, "旧任务"), task("gone", delete=True)])
        self.service.live = {
            A: task(version=8, complete=True, taskSort=21),
            C: task(C, "新任务"),
            B: task(B, "旧任务", deleting=True),
        }
        files = self.files()
        diff = self.invoke("diff", backup)
        self.assertEqual(diff["total"], 3)
        rows = {row["task_id"]: row for row in diff["differences"]}
        self.assertEqual(
            {k: r["state"] for k, r in rows.items()}, {A: "changed", B: "missing", C: "only_remote"}
        )
        self.assertEqual(rows[A]["current_version"], 8)
        self.assertEqual(rows[A]["fields"], {"complete": {"backup": False, "current": True}})
        self.assertEqual(self.invoke("diff", backup, "--task", "Abc123")["differences"], [rows[A]])
        self.assertEqual(self.files(), files)
        self.assertEqual(self.service.submissions, [])

    def test_preview_does_not_write_cache_history_backup_or_cloud(self):
        self.service.live[A] = task()
        self.assertIsNone(self.invoke("backup", "--dry-run")["backup_id"])
        self.assertFalse(self.root.exists())
        backup = self.store.backup([task(B, "缺失")])
        op = self.store.record(None, task(), "新增")
        files, live = self.files(), deepcopy(self.service.live)
        for command in [("restore", backup), ("revert", op)]:
            preview = self.invoke(*command, "--dry-run", "--yes")
            self.assertTrue(preview["dry_run"])
            self.assertFalse(preview["committed"])
            self.assertEqual(preview["affected"], 1)
            self.assertEqual(preview["results"][0]["status"], "preview")
        self.assertEqual(self.service.reads, [False, False, False])
        self.assertEqual(self.service.submissions, [])
        self.assertEqual(self.service.live, live)
        self.assertEqual(self.files(), files)

    def test_overwrite_requires_confirmation_task_and_current_version(self):
        backup = self.store.backup([task(B, "缺失"), task()])
        self.service.live[A] = task(complete=True, version=9)
        self.invoke("restore", backup, "--yes", error="conflict")
        self.invoke("restore", backup, "--expect-version", "9", "--yes", error="invalid_input")
        self.invoke("restore", backup, "--task", A, "--yes", error="conflict")
        self.invoke("restore", backup, "--task", A, "--expect-version", "4", "--yes", error="conflict")
        self.invoke("restore", backup, "--task", A, "--expect-version", "9", error="invalid_input")
        self.assertEqual(self.service.submissions, [])
        self.assertEqual(self.store.list_entries(), [])

    def test_restore_records_before_push_and_finalizes_same_id_then_reverts(self):
        backup = self.store.backup([task(taskDescribe="旧注释", taskSort=2)])
        before = task(taskDescribe="新注释", taskSort=40, version=9)
        self.service.live = {A: before, C: task(C, "不相关")}
        result = self.invoke("restore", backup, "--task", A, "--expect-version", "9", "--yes")
        operation = result["operation_id"]
        (pending,) = self.service.pending
        self.assertEqual(pending["id"], operation)
        self.assertEqual(pending["before"], before)
        self.assertFalse(pending["verified"])
        self.assertEqual(pending["after"], self.service.submissions[0])
        self.assertEqual(pending["after"]["version"], 9)
        (finalized,) = self.invoke("history", "Abc123")["entries"]
        self.assertEqual(finalized, {**pending, "verified": True, "after": self.service.live[A]})
        self.assertEqual(finalized["after"]["version"], result["version"])
        self.assertEqual(self.service.live[A]["taskSort"], 40)
        self.assertEqual(self.service.live[A]["taskDescribe"], "旧注释")
        self.assertEqual(self.invoke("diff", backup, "--task", A)["total"], 0)
        self.assertEqual(self.invoke("restore", backup, "--yes")["affected"], 0)
        undo = self.invoke("revert", operation, "--yes")
        self.assertTrue(undo["verified"])
        self.assertEqual(self.service.live[A]["taskDescribe"], "新注释")
        self.assertEqual(self.service.live[C], task(C, "不相关"))
        (latest,) = self.invoke("history", A, "--limit", "1")["entries"]
        self.assertEqual(latest["id"], undo["operation_id"])
        self.assertNotEqual(latest["id"], operation)
        self.invoke("revert", operation, "--yes", error="conflict")
        self.assertEqual(len(self.service.submissions), 2)

    def test_recheck_detects_race_before_overwriting(self):
        backup = self.store.backup([task()])
        before = task(complete=True)
        self.service.live[A] = before
        with patch.object(self.service, "snapshot_full", side_effect=[[before], [task(version=5)]]):
            self.invoke(
                "restore", backup, "--task", A, "--expect-version", "4", "--yes", error="conflict"
            )
        self.assertEqual(self.service.submissions, [])
        self.assertEqual(self.store.list_entries(), [])

    def test_restore_missing_creates_fresh_copy_once_without_reviving_deleted_id(self):
        backup = self.store.backup([task(complete=True), task(B, "过期", status="delete")])
        self.service.live = {A: task(delete=True), C: task(C, "别的任务")}
        result = self.invoke("restore", backup, "--yes")
        key = result["task_id"]
        self.assertNotIn(key, (A, B, C))
        self.assertTrue(self.service.live[key]["complete"])
        self.assertEqual(self.service.live[key]["taskContent"], "写周报")
        self.assertEqual(self.service.live[key]["userId"], 7)
        self.assertEqual(self.service.submissions[0]["version"], 0)
        self.assertTrue(self.service.live[A]["delete"])
        self.invoke("restore", backup, "--yes", error="conflict")
        self.assertEqual(len(self.service.submissions), 1)
        self.assertEqual(len(self.store.list_entries()), 1)

    def test_duplicate_copies_in_one_plan_stop_before_any_submission(self):
        backup = self.store.backup([task(), task(B)])
        self.invoke("restore", backup, "--yes", error="conflict")
        self.assertEqual(self.service.submissions, [])
        self.assertEqual(self.store.list_entries(), [])

    def test_revert_add_deletes_then_revert_delete_rebuilds_only_once(self):
        self.service.live[A] = task()
        op = self.store.record(None, task(), "新增")
        self.invoke("revert", op, error="invalid_input")
        removal = self.invoke("revert", op, "--yes")["operation_id"]
        self.assertNotIn(A, self.service.live)
        (last,) = self.invoke("history", "Abc123", "--limit", "1")["entries"]
        self.assertEqual(last["id"], removal)
        self.assertTrue(last["after"]["delete"])
        self.assertTrue(last["verified"])
        copied = self.invoke("revert", removal, "--yes")["task_id"]
        self.assertNotEqual(copied, A)
        self.assertEqual(self.service.live[copied]["taskContent"], "写周报")
        self.invoke("revert", removal, "--yes", error="conflict")
        self.assertEqual(len(self.service.live), 1)
        self.assertEqual(len(self.service.submissions), 2)

    def test_revert_refuses_stale_version_changed_content_and_unverified_record(self):
        op = self.store.record(None, task(), "新增")
        for live in (task(version=5), task(complete=True)):
            self.service.live[A] = live
            self.invoke("revert", op, "--yes", error="conflict")
        self.service.live[A] = task()
        pending = self.store.record(None, task(), "新增", verified=False)
        self.invoke("revert", pending, "--yes", error="conflict")
        self.assertEqual(self.service.submissions, [])
        self.assertEqual(self.invoke("history")["returned"], 2)

    def test_unverified_commit_retains_ack_version_and_stops_batch(self):
        self.service.refresh = False
        backup = self.store.backup([task(), task(B, "第二条")])
        result = self.invoke("restore", backup, "--yes", error="verification_pending")
        first, second = result["results"]
        self.assertEqual((first["status"], second["status"]), ("unverified", "skipped"))
        self.assertEqual((result["committed_count"], result["verified_count"]), (1, 0))
        (entry,) = self.store.list_entries()
        self.assertFalse(entry["verified"])
        self.assertEqual(entry["id"], first["operation_id"])
        self.assertEqual(entry["after"]["version"], self.service.version)
        self.invoke("revert", entry["id"], "--yes", error="conflict")
        self.assertEqual(len(self.service.submissions), 1)

    def test_history_ambiguous_short_code_is_rejected_even_with_limit_one(self):
        other = "tid_7Abc123_1700000000003"
        op = self.store.record(None, task(), "新增")
        self.store.record(None, task(other), "新增")
        self.invoke("history", "Abc123", "--limit", "1", error="invalid_input")
        self.assertEqual(self.invoke("history", A)["entries"][0]["id"], op)
        self.assertEqual(self.service.reads, [])


if __name__ == "__main__":
    unittest.main()
