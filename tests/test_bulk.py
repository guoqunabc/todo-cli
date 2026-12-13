"""CLI → HTTP → journal and history, using an isolated fictional cloud."""

from __future__ import annotations

import io
import json
import unittest
from unittest import mock
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

from tests import test_cli_contract as contract
from todo_cli import cli, writes
from todo_cli.batch_journal import BatchJournal


class GroupTest(unittest.TestCase):
    call = contract.OfflineContract.call

    def setUp(self):
        contract.OfflineContract.setUp(self)
        self.enterContext(
            mock.patch("socket.socket.connect", side_effect=AssertionError("network"))
        )
        self.fault = None
        self.pushed = []
        self.path_in = self.home / "tasks.json"
        self.rows = [
            dict(content=f"任务{i}", complete=i < 8, due="2032-03-01", cat="学习")
            for i in range(10)
        ]
        self.path_in.write_text(json.dumps(self.rows))
        self.command = ["import", str(self.path_in), "--check-duplicate"]

    def response(self, req, timeout):
        name = urlsplit(req.full_url).path.split("/")[-1]
        if name == "getCategoryList" and (
            self.fault == "renamed" or (self.fault == "rename_after_push" and self.pushed)
        ):
            self.calls.append(name)
            categories = [{"categoryId": 12, "categoryName": "新名称"}]
            return io.BytesIO(json.dumps({"ret": True, "data": {"list": categories}}).encode())
        if name == "syncGetData" and self.fault == "crash_read" and self.pushed:
            raise SystemExit(88)
        if name == "syncGetData" and self.fault == "no_read" and self.pushed:
            raise HTTPError(req.full_url, 429, "busy", {"Retry-After": "15"}, None)
        if name != "syncPushData":
            return contract.OfflineContract.response(self, req, timeout)
        self.calls.append(name)
        tasks = json.loads(parse_qs(req.data.decode())["tasksJson"][0])
        self.pushed.append(tasks)
        if self.fault == "crash":
            raise SystemExit(87)
        if self.fault == "busy":
            raise HTTPError(req.full_url, 429, "busy", {"Retry-After": "12"}, None)
        acks = []
        for i, task in enumerate(tasks):
            key = task["taskId"]
            if self.fault == "partial" and i == 1:
                acks.append(dict(taskId=key, succeed=False))
                continue
            if self.fault == "lost" and i == 1:
                continue
            self.version += 1
            acks.append(dict(taskId=key, succeed=True, version=self.version))
            self.tasks[key] = dict(task, status="sync", version=self.version)
            if self.fault == "mismatch" and i == 2:
                self.tasks[key]["complete"] = False
            if self.fault == "deleting" and i == 0:
                self.tasks[key]["deleting"] = True
            if self.fault == "stale" and i == 0:
                self.tasks[key]["version"] -= 1
        if self.fault == "lost":
            raise ConnectionResetError()
        if self.fault == "invalid":
            acks[-1] = acks[0]
        return io.BytesIO(json.dumps(dict(ret=True, data={"list": acks[::-1]})).encode())

    def submit(self, *, code=0):
        plan = self.call(*self.command, "--dry-run")
        return self.call(*self.command, "--plan-id", plan["plan_id"], "--yes", exit_code=code)

    def test_two_groups_mixed_completion_and_shared_readback(self):
        result = self.submit()
        self.assertEqual([len(g) for g in self.pushed], [5, 5])
        self.assertEqual(result["verified_count"], 10)
        self.assertEqual([t["complete"] for t in self.tasks.values()], [True] * 8 + [False] * 2)
        self.assertEqual(self.calls.count("syncGetData"), 4)
        self.assertEqual(len(self.calls), 19)
        self.assertEqual(self.call("pending")["total"], 0)
        history = self.call("history")["entries"]
        self.assertEqual(len(history), 10)
        self.assertTrue(all(h["verified"] for h in history))
        self.assertEqual({r["operation_id"] for r in result["results"]}, {h["id"] for h in history})
        self.assertEqual(self.call("list", "--all", "--refresh")["total"], 10)
        self.assertEqual(len(self.calls), 22)
        self.call(*self.command, "--yes", exit_code=1)
        self.assertEqual(len(self.pushed), 2)

    def test_direct_category_id_binds_reviewed_name(self):
        self.path_in.write_text(json.dumps([{"content": "示例", "cat": "12"}]))
        plan = self.call(*self.command, "--dry-run")
        self.assertEqual(plan["category_names"], {"12": "学习"})
        self.fault = "renamed"
        data = self.call(*self.command, "--yes", "--plan-id", plan["plan_id"], exit_code=1)
        self.assertEqual(data["error"]["code"], "conflict")
        self.assertFalse(self.pushed)

    def test_category_rename_between_groups_stops_without_replay(self):
        self.fault = "rename_after_push"
        result = self.submit(code=1)
        self.assertEqual(result["error"]["code"], "conflict")
        self.assertEqual(result["verified_count"], 5)
        self.assertEqual(len(self.pushed), 1)
        preview = self.call("pending", "resume", result["batch_id"], "--dry-run")
        self.assertEqual(preview["ready"], 5)
        self.assertEqual(preview["results"][5]["category_name"], "新名称")

    def test_pending_deletion_cannot_verify_grouped_write(self):
        self.fault = "deleting"
        result = self.submit(code=1)
        self.assertEqual(result["results"][0]["status"], "mismatch")
        self.assertEqual(len(self.pushed), 1)
        preview = self.call("pending", "resume", result["batch_id"], "--dry-run")
        self.assertEqual(preview["results"][0]["status"], "blocked")

    def test_serial_reference_workflow(self):
        # Same fictional payload, but import as pending, then preview and complete eight separately.
        self.path_in.write_text(json.dumps([dict(r, complete=False) for r in self.rows]))
        self.call(*self.command, "--dry-run")
        data = self.call(*self.command, "--yes")
        self.call("list", "--all", "--refresh")
        for row in data["results"][:8]:
            key = row["task_id"]
            prior = self.call("done", key, "--dry-run")["results"][0]["before_version"]
            self.call("done", key, "--expect-version", str(prior))
        self.call("list", "--all", "--refresh")
        self.assertEqual([t["complete"] for t in self.tasks.values()], [True] * 8 + [False] * 2)
        self.assertEqual(len(self.pushed), 18)
        self.assertEqual(len(self.calls), 152)

    def test_plan_mutations_and_size(self):
        plan = self.call(*self.command, "--dry-run")
        self.call(*self.command, "--batch-size", "6", "--dry-run", exit_code=2)
        self.call(*self.command, "--batch-size", "3", "--yes", exit_code=2)
        self.call(
            *self.command, "--batch-size", "3", "--plan-id", plan["plan_id"], "--yes", exit_code=1
        )
        self.rows[2]["complete"] = False
        self.path_in.write_text(json.dumps(self.rows))
        self.call(*self.command, "--plan-id", plan["plan_id"], "--yes", exit_code=1)
        self.assertFalse(self.pushed)
        self.command += ["--batch-size", "3"]
        self.submit()
        self.assertEqual([len(g) for g in self.pushed], [3, 3, 3, 1])

    def test_mixed_category_preview_and_offline_binding(self):
        self.path_in.write_text(json.dumps(["first", {"content": "second", "cat": "学习"}]))
        self.command = self.command[:2]
        self.assertEqual(self.submit()["verified_count"], 2)
        self.path_in.write_text(json.dumps(["third", "fourth"]))
        self.assertNotIn("plan_id", self.call(*self.command, "--dry-run"))
        self.command += ["--bind-account"]
        self.assertEqual(self.submit()["verified_count"], 2)

    def test_version_change_and_skipping_unchanged(self):
        self.submit()
        self.command = ["done", *self.tasks]
        plan = self.call(*self.command, "--dry-run")
        first = next(iter(self.tasks.values()))
        self.version += 1
        first["version"] = self.version
        self.call(*self.command, "--yes", "--plan-id", plan["plan_id"], exit_code=1)
        self.assertEqual(len(self.pushed), 2)
        self.calls.clear()
        data = self.submit()
        self.assertEqual(data["verified_count"], 2)
        self.assertEqual(len(self.pushed[-1]), 2)
        self.assertEqual(self.calls.count("syncGetData"), 2)
        self.command = ["undo", *self.tasks]
        self.assertEqual(self.submit()["verified_count"], 10)
        self.command = ["postpone", *self.tasks, "--days", "1"]
        self.assertEqual(self.submit()["verified_count"], 10)

    def test_partial_rejection_and_resume(self):
        self.fault = "partial"
        data = self.submit(code=1)
        self.assertEqual(len(self.pushed), 1)
        self.assertEqual(data["verified_count"], 4)
        self.assertEqual(data["skipped_count"], 5)
        self.assertEqual(data["results"][1]["status"], "failed")
        self.assertEqual(data["results"][4]["status"], "verified")
        self.fault = None
        cmd = ("pending", "resume", data["batch_id"])
        p = self.call(*cmd, "--dry-run")
        self.assertEqual(p["ready"], 6)
        self.assertEqual(self.call(*cmd, "--plan-id", p["plan_id"], "--yes")["verified_count"], 6)
        self.assertEqual(self.call("pending")["total"], 0)
        self.assertEqual(len(self.tasks), 10)

    def test_unconfirmed_effects_block_replay(self):
        self.fault = "lost"
        data = self.submit(code=1)
        self.assertEqual(data["unknown_count"], 1)
        self.assertEqual(data["verified_count"], 4)
        plan = self.call("pending", "resume", data["batch_id"], "--dry-run")
        self.assertEqual((plan["blocked"], plan["ready"]), (1, 5))
        self.assertEqual(len(self.pushed), 1)

    def test_crash_blocks_all_inflight(self):
        self.fault = "crash"
        plan = self.call(*self.command, "--dry-run")
        with self.assertRaises(SystemExit) as stopped:
            cli.entrypoint([*self.command, "--plan-id", plan["plan_id"], "--yes", "--json"])
        self.assertEqual(stopped.exception.code, 87)
        bid = self.call("pending")["batches"][0]["batch_id"]
        plan = self.call("pending", "resume", bid, "--dry-run")
        self.assertEqual((plan["blocked"], plan["ready"]), (5, 5))
        self.assertEqual(len(self.pushed), 1)

    def test_crash_after_ack_guards_history_and_blocks_stale_version(self):
        self.fault = "crash_read"
        plan = self.call(*self.command, "--dry-run")
        with self.assertRaises(SystemExit) as stopped:
            cli.entrypoint([*self.command, "--plan-id", plan["plan_id"], "--yes", "--json"])
        self.assertEqual(stopped.exception.code, 88)
        self.fault = None
        bid = self.call("pending")["batches"][0]["batch_id"]
        first, second = list(self.tasks.values())[:2]
        first["version"] -= 1
        second["version"] += 1
        data = self.call("pending", "reconcile", bid, "--yes")
        self.assertEqual(data["results"][0]["status"], "blocked")
        self.assertEqual(data["results"][1]["history_status"], "manual_check")
        self.assertEqual(data["results"][2]["history_status"], "repaired")
        self.assertEqual(len(self.pushed), 1)

    def test_no_readback_and_rate_limited(self):
        self.fault = "no_read"
        data = self.submit(code=1)
        self.assertEqual(data["pending_verification_count"], 5)
        self.assertEqual(len(self.pushed), 1)
        self.fault = None
        self.call("pending", "reconcile", data["batch_id"], "--yes")
        self.assertTrue(all(h["verified"] for h in self.call("history")["entries"]))
        self.fault = "busy"
        self.command = ["undo", *self.tasks]
        data = self.submit(code=1)
        self.assertEqual(data["unknown_count"], 5)
        self.assertEqual(data["error"]["code"], "rate_limited")
        self.assertEqual(len(self.pushed), 2)

    def test_single_receipt_survives_readback_limit(self):
        self.fault = "no_read"
        result = self.call("add", "已确认", "--complete", exit_code=1)
        self.assertEqual(len(self.pushed), 1)
        self.assertEqual(result["error"]["code"], "rate_limited")
        self.assertEqual(result["error"]["retry_after"], 15)
        self.assertTrue(result["committed"])
        self.assertEqual(result["status"], "unverified")
        self.assertEqual(result["version"], self.version)
        self.assertEqual(result["pending_verification_count"], 1)

    def test_invalid_acks_use_readback_only(self):
        self.fault = "invalid"
        data = self.submit()
        self.assertTrue(all(r["recovered_from_ambiguous"] for r in data["results"]))
        self.assertEqual(len(self.pushed), 2)

    def test_stale_item_stops_next_group(self):
        self.fault = "stale"
        data = self.submit(code=1)
        self.assertEqual(data["results"][0]["status"], "unverified")
        review = self.call("pending", "resume", data["batch_id"], "--dry-run")
        self.assertEqual(review["results"][0]["status"], "blocked")
        self.assertEqual(len(self.pushed), 1)

    def test_mismatch_is_committed(self):
        self.fault = "mismatch"
        data = self.submit(code=1)
        self.assertEqual(data["results"][2]["status"], "mismatch")
        self.assertEqual((data["committed_count"], data["verified_count"]), (5, 4))
        self.assertEqual(len(self.pushed), 1)

    def test_journal_failure_before_send(self):
        with mock.patch.object(BatchJournal, "mark_many", side_effect=OSError("write failed")):
            data = self.submit(code=1)
        self.assertEqual(data["committed_count"], 0)
        self.assertFalse(self.pushed)

    def test_change_before_second_group(self):
        self.submit()
        self.command = ["undo", *self.tasks]
        original = writes.verify_current

        def edit(change, latest):
            original(change, latest)
            if change.id == list(self.tasks)[4]:
                self.version += 1
                self.tasks[list(self.tasks)[5]]["version"] = self.version

        with mock.patch.object(writes, "verify_current", side_effect=edit):
            data = self.submit(code=1)
        self.assertEqual(data["error"]["code"], "conflict")
        self.assertEqual(len(self.pushed), 3)
