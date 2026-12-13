"""Offline acceptance of pending recovery through the CLI and a fictional HTTP service."""

from __future__ import annotations

import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock
from urllib.parse import parse_qs, urlsplit

from tests import test_pending_cli as pending
from todo_cli import auth, cli
from todo_cli.batch_journal import BatchJournal


class RecoveryAcceptanceTest(unittest.TestCase):
    # Reuse the temporary HOME, fake credentials, HTTP transport and tasks, not the test cases.
    call = pending.PendingTest.call
    preview = pending.PendingTest.preview
    resume = pending.PendingTest.resume

    def setUp(self):
        pending.PendingTest.setUp(self)
        self.enterContext(mock.patch.object(auth, "record", return_value=({}, [])))
        guards = ("socket.getaddrinfo", "socket.socket.connect", "todo_cli.keychain._frameworks")
        for target in guards:
            self.enterContext(mock.patch(target, side_effect=AssertionError(target)))
        self.push_fault = None
        self.remove_category = False
        self.change_on_snapshot = None

    def response(self, req, timeout):
        method = urlsplit(req.full_url).path.rsplit("/", 1)[-1]
        if method == "getCategoryList" and self.remove_category:
            return io.BytesIO(b'{"ret":true,"data":{"list":[]}}')
        if method == "syncGetData" and self.change_on_snapshot is not None:
            self.change_on_snapshot -= 1
            if self.change_on_snapshot == 0:
                self.version += 1
                self.tasks[self.ids[2]].update(version=self.version, taskContent="其他设备修改")
        if method != "syncPushData" or not self.push_fault:
            return pending.PendingTest.response(self, req, timeout)

        fault, self.push_fault = self.push_fault, None
        [task] = json.loads(parse_qs(req.data.decode())["tasksJson"][0])
        key = task["taskId"]
        if fault == "duplicate_ack":
            # Keep both keys on the wire. A Python dict would silently discard the first one.
            self.attempts.append(key)
            ack = '{"taskId":%s,"version":%d,"succeed":true,"succeed":false}' % (
                json.dumps(key),
                self.version + 1,
            )
            return io.BytesIO(('{"ret":true,"data":{"list":[' + ack + "]}}").encode())

        reply = pending.PendingTest.response(self, req, timeout)
        if fault == "lost_delete":
            self.assertTrue(task["deleting"])
            self.assertNotIn(key, self.tasks)  # No tombstone in the next snapshot.
            raise ConnectionResetError("delete response lost")
        self.assertEqual(fault, "newer_version")
        # Keep the original ACK, but let another client advance the version before readback.
        self.version += 1
        self.tasks[key].update(version=self.version, updateTime=4102444800000)
        return reply

    def rejected_plan(self, command, *targets):
        self.outcomes = ["reject"]
        result = self.call(command, *targets, "--yes", exit_code=1)
        bid = result["batch_id"]
        plan = self.preview(bid)
        self.assertEqual([r["status"] for r in plan["results"]], ["ready"] * len(targets))
        self.assertEqual(self.attempts, [plan["results"][0]["task_id"]])
        self.attempts.clear()  # Count only requests from recovery onward.
        return bid, plan

    def assert_uncertain_stops_batch(self, command, fault):
        bid, plan = self.rejected_plan(command, *self.ids)
        self.push_fault = fault
        result = self.resume(bid, plan, code=1)
        self.assertEqual(self.attempts, self.ids[:1])
        statuses = [r["status"] for r in result["results"]]
        self.assertEqual(statuses, ["unknown", "skipped", "skipped"])
        self.assertIsNone(result["results"][0]["committed"])
        self.assertEqual(result["verified_count"], 0)
        self.call("pending", "reconcile", bid, "--yes")
        self.assertEqual(self.preview(bid)["results"][0]["status"], "blocked")
        self.assertEqual(self.resume(bid, plan, code=1)["error"]["code"], "conflict")
        self.assertEqual(self.attempts, self.ids[:1])

    def test_duplicate_ack_keys_do_not_authorize_replay(self):
        self.assert_uncertain_stops_batch("done", "duplicate_ack")

    def test_missing_task_after_lost_delete_is_not_proof_of_success(self):
        self.assert_uncertain_stops_batch("rm", "lost_delete")
        self.assertFalse(self.call("history", self.ids[0])["entries"][0]["verified"])

    def assert_resume_blocked(self, bid, plan):
        # Both a blocked report and a command-level conflict are safe if no push was sent.
        output = io.StringIO()
        args = ["pending", "resume", bid, "--plan-id", plan["plan_id"], "--yes", "--json"]
        with redirect_stdout(output), redirect_stderr(io.StringIO()):
            try:
                cli.entrypoint(args)
            except SystemExit as exc:
                self.assertIn(exc.code, (0, 1))
        self.assertEqual(self.attempts, [])
        result = json.loads(output.getvalue())
        conflict = result.get("error", {}).get("code") == "conflict"
        self.assertTrue(result.get("blocked", 0) > 0 or conflict, result)

    def test_third_target_changes_between_resume_and_first_push(self):
        bid, plan = self.rejected_plan("done", *self.ids)
        self.change_on_snapshot = 2  # Approval check passes; first pre-send check sees the edit.
        self.assert_resume_blocked(bid, plan)
        self.assertEqual(self.tasks[self.ids[2]]["taskContent"], "其他设备修改")

    def test_reconcile_cannot_enable_revert_across_versions_after_crash(self):
        bid, plan = self.rejected_plan("done", *self.ids)
        self.push_fault = "newer_version"
        mark = BatchJournal.mark

        def crash_before_result(journal, batch_id, index, status, **kwargs):
            if status == "verified":
                raise SystemExit(87)
            return mark(journal, batch_id, index, status, **kwargs)

        args = ["pending", "resume", bid, "--plan-id", plan["plan_id"], "--yes", "--json"]
        with mock.patch.object(BatchJournal, "mark", crash_before_result):
            with self.assertRaises(SystemExit) as stop:
                cli.entrypoint(args)
        self.assertEqual(stop.exception.code, 87)
        item = self.journal.load(bid)["items"][0]
        self.assertEqual(item["status"], "in_flight")
        op = item["operation_id"]
        for stage in ("before", "after"):
            if stage == "after":
                self.call("pending", "reconcile", bid, "--yes")
            with self.subTest(reconcile=stage):
                entry = self.call("history", self.ids[0])["entries"][0]
                self.assertEqual(entry["id"], op)
                self.assertFalse(entry["verified"])
                denied = self.call("revert", op, "--dry-run", exit_code=1)
                self.assertEqual(denied["error"]["code"], "conflict")
        self.assertEqual(self.attempts, self.ids[:1])

    def test_import_category_removed_after_approval(self):
        source = self.home / "fictional.json"
        source.write_text('[{"content":"虚构导入","cat":"12"}]', encoding="utf-8")
        bid, plan = self.rejected_plan("import", str(source))
        self.assertEqual(plan["results"][0]["changes"]["standbyInt1"]["after"], 12)
        self.remove_category = True
        self.assert_resume_blocked(bid, plan)
