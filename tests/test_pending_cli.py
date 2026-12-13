"""End-to-end crash recovery with real command invocations against an in-memory server."""

from __future__ import annotations

import io
import json
import unittest
from unittest import mock
from urllib.parse import parse_qs, urlsplit

from tests import test_cli_contract as contract
from todo_cli import cli
from todo_cli.batch_journal import BatchJournal
from todo_cli.client import API_BASE
from todo_cli.credentials import Credentials
from todo_cli.errors import DomainError


class PendingTest(unittest.TestCase):
    call = contract.OfflineContract.call

    def setUp(self):
        self.outcomes = []
        self.attempts = []
        contract.OfflineContract.setUp(self)
        self.journal = BatchJournal(self.creds, API_BASE)
        for idx in range(1, 4):
            key = f"tid_100Fake0{idx}_1700000000000"
            self.tasks[key] = dict(
                taskId=key,
                taskContent=f"示例{idx}",
                userId=100,
                version=idx,
                delete=False,
                complete=False,
                status="sync",
                todoTime=0,
            )
        self.ids = list(self.tasks)

    def response(self, req, timeout):
        if urlsplit(req.full_url).path.endswith("/syncPushData"):
            [task] = json.loads(parse_qs(req.data.decode())["tasksJson"][0])
            self.attempts.append(task["taskId"])
            mode = self.outcomes.pop(0) if self.outcomes else "ok"
            if mode == "reject":
                return io.BytesIO(b'{"ret":false,"code":100}')
            if mode == "lost":
                raise ConnectionResetError("network")
            if mode == "crash":
                raise SystemExit(87)
            if mode == "late":
                self.late = task
                raise ConnectionResetError("delayed")
        return contract.OfflineContract.response(self, req, timeout)

    def interrupt(self, mode="reject"):
        self.outcomes = ["ok", mode]
        data = self.call("done", *self.ids, "--yes", exit_code=1)
        self.assertEqual(self.attempts, self.ids[:2])
        self.assertEqual(data["results"][2]["status"], "skipped")
        return data["batch_id"]

    def preview(self, bid):
        return self.call("pending", "resume", bid, "--dry-run")

    def resume(self, bid, p, code=0):
        return self.call("pending", "resume", bid, "--plan-id", p["plan_id"], "--yes", exit_code=code)

    def test_rejected_mid_batch_and_token_rotation(self):
        bid = self.interrupt()
        self.assertEqual(self.call("pending")["batches"][0]["remaining"], 2)
        self.assertEqual(self.call("auth", "events")["events"][0]["pending_count"], 1)
        new = Credentials("fictional-replacement", 100, source="env")
        with mock.patch.object(cli, "load_credentials", return_value=new):
            v = self.call("auth", "verify")
            self.assertEqual(v["notification"]["event"], "auth_recovered")
            files = {p: p.read_bytes() for p in self.home.rglob("*") if p.is_file()}
            p = self.preview(bid)
            self.assertEqual([r["status"] for r in p["results"]], ["verified", "ready", "ready"])
            self.assertEqual(files, {p: p.read_bytes() for p in self.home.rglob("*") if p.is_file()})
            self.call("pending", "resume", bid, "--yes", exit_code=2)
            self.assertEqual(self.resume(bid, p)["verified_count"], 2)
            self.assertEqual(self.call("pending", "list")["total"], 0)
            self.assertEqual(self.attempts, self.ids[:2] + self.ids[1:])
            self.resume(bid, p, 1)
            self.assertEqual(len(self.attempts), 4)

    def test_lost_response_not_replayed(self):
        bid = self.interrupt("lost")
        p = self.preview(bid)
        self.assertEqual([r["status"] for r in p["results"]], ["verified", "blocked", "ready"])
        result = self.resume(bid, p)
        self.assertEqual(result["blocked"], 1)
        self.assertEqual(self.attempts, self.ids)
        self.assertEqual(self.call("pending")["batches"][0]["remaining"], 1)
        self.assertFalse(self.tasks[self.ids[1]]["complete"])

    def test_remote_late_arrival_and_reconcile(self):
        bid = self.interrupt("late")
        p = self.preview(bid)
        self.tasks[self.ids[1]].update(complete=True, version=45)
        self.version = 45
        self.assertEqual(self.resume(bid, p, 1)["error"]["code"], "conflict")
        self.call("pending", "reconcile", bid, "--yes")
        self.assertEqual(self.call("pending")["batches"][0]["remaining"], 1)
        self.assertEqual(len(self.attempts), 2)
        self.resume(bid, self.preview(bid))
        self.assertEqual(self.attempts, self.ids)

    def test_conflicts_changed_after_approval(self):
        bid = self.interrupt()
        p = self.preview(bid)
        self.tasks[self.ids[-1]].update(version=50, taskContent="其他设备更新")
        self.version = 50
        self.resume(bid, p, 1)
        self.assertEqual(len(self.attempts), 2)
        fresh = self.preview(bid)
        self.assertEqual(fresh["blocked"], 1)
        self.resume(bid, fresh)
        self.assertEqual(self.attempts[-1], self.ids[1])
        self.assertFalse(self.tasks[self.ids[-1]]["complete"])

    def test_no_cross_account_or_concurrent_resume(self):
        bid = self.interrupt()
        p = self.preview(bid)
        with self.journal.lock(bid):
            self.resume(bid, p, 1)
        with mock.patch.object(
            cli, "load_credentials", return_value=Credentials("fictional-other", 300)
        ):
            self.call("pending", "inspect", bid, exit_code=1)
            self.resume(bid, p, 1)
        self.assertEqual(len(self.attempts), 2)

    def test_abrupt_termination_leaves_flight_marker(self):
        self.outcomes = ["crash"]
        with self.assertRaises(SystemExit) as stop:
            cli.entrypoint(["done", *self.ids, "--yes", "--json"])
        self.assertEqual(stop.exception.code, 87)
        bid = self.call("pending")["batches"][0]["batch_id"]
        items = self.call("pending", "inspect", bid)["results"]
        self.assertEqual([r["status"] for r in items], ["in_flight", "pending", "pending"])
        self.assertTrue(items[0]["operation_id"])
        self.assertEqual(self.preview(bid)["results"][0]["status"], "blocked")
        self.assertEqual(len(self.attempts), 1)

    def test_import_frozen_ids_and_duplicate_protection(self):
        f = self.home / "import.json"
        f.write_text('["收材料", "改文稿", "看邮件"]')
        self.outcomes = ["ok", "reject"]
        bid = self.call("import", str(f), "--yes", exit_code=1)["batch_id"]
        planned = self.journal.plans(bid)
        self.tasks["another"] = {
            "taskId": "another",
            "userId": 100,
            "taskContent": "改文稿",
            "todoTime": 0,
        }
        self.version += 1
        p = self.preview(bid)
        self.assertEqual([r["status"] for r in p["results"]], ["verified", "conflict", "ready"])
        self.resume(bid, p)
        self.assertEqual(self.attempts[-1], planned[2].id)
        self.assertEqual(len(self.attempts), 3)

    def test_failed_local_ack_does_not_hide_remote_commit(self):
        original = BatchJournal.mark

        def deny(obj, batch_id, index, status, **kw):
            if status == "verified":
                raise DomainError("模拟磁盘已满")
            return original(obj, batch_id, index, status, **kw)

        with mock.patch.object(BatchJournal, "mark", deny):
            d = self.call("done", *self.ids, "--yes", exit_code=1)
        self.assertEqual(d["verified_count"], 1)
        self.assertEqual(d["error"]["code"], "journal_error")
        self.assertEqual(self.attempts, self.ids[:1])
        self.assertEqual(self.preview(d["batch_id"])["ready"], 2)

    def test_shared_write_lock_and_concurrent_restore(self):
        from todo_cli.state_store import PrivateStore

        first = self.interrupt()
        before = list(self.attempts)
        p = self.preview(first)
        with PrivateStore().lock("submission"):
            self.call("add", "不应写入", exit_code=1)
            self.resume(first, p, 1)
            self.call("auth", "logout", "--yes", exit_code=1)
        self.assertEqual(self.attempts, before)

    def test_recovery_detects_id_taken_after_preview_and_recheck(self):
        f = self.home / "new.json"
        f.write_text('["虚构导入"]')
        self.outcomes = ["reject"]
        bid = self.call("import", str(f), "--yes", exit_code=1)["batch_id"]
        p = self.preview(bid)
        key = self.journal.plans(bid)[0].id
        original = BatchJournal.reconcile

        def interleaved(obj, identifier, tasks, *, persist=False):
            rows = original(obj, identifier, tasks, persist=persist)
            if persist:
                self.tasks[key] = dict(
                    taskId=key, taskContent="其他设备占用", version=50, complete=False
                )
                self.version = 50
            return rows

        with mock.patch.object(BatchJournal, "reconcile", interleaved):
            self.assertEqual(self.resume(bid, p, 1)["error"]["code"], "conflict")
        self.assertEqual(self.attempts, [key])

    def test_delayed_commit_repairs_the_same_operation(self):
        bid = self.interrupt("late")
        op = self.journal.load(bid)["items"][1]["operation_id"]
        self.tasks[self.ids[1]].update(complete=True, version=121)
        self.version = 121
        self.assertFalse(self.call("history", self.ids[1])["entries"][0]["verified"])
        self.call("pending", "reconcile", bid, "--yes")
        recent = self.call("history", self.ids[1])["entries"][0]
        self.assertEqual(recent["id"], op)
        self.assertTrue(recent["verified"])
        self.assertEqual(recent["after"]["version"], 121)
        self.assertEqual(len(self.attempts), 2)

    def test_server_task_account_must_match(self):
        self.tasks[self.ids[0]]["userId"] = 200
        result = self.call("list", "--refresh", exit_code=1)
        self.assertEqual(result["error"]["code"], "protocol")
        self.assertFalse(self.path.exists())
        self.assertFalse(self.attempts)
