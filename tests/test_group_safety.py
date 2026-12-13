"""Offline regression tests for grouped writes and interrupted pending resumes."""

from __future__ import annotations

import io
import json
import unittest
from unittest import mock
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

from tests import test_cli_contract as contract
from todo_cli import cli

FIRST = "tid_100Ab3dE6_1900000000000"
SECOND = "tid_100Bc4eF7_1900000000001"


class GroupSafetyTest(unittest.TestCase):
    call = contract.OfflineContract.call

    def setUp(self):
        self.enterContext(mock.patch("socket.socket.connect", side_effect=AssertionError("network")))
        contract.OfflineContract.setUp(self)
        self.pushes = []
        self.reject = set()
        self.lose_response = False
        self.precheck_limit = False
        self.readback_fault = None
        self.awaiting_readback = False

    def response(self, req, timeout):
        method = urlsplit(req.full_url).path.rsplit("/", 1)[-1]
        if self.precheck_limit and method == "getCurrentVersion":
            self.calls.append(method)
            raise HTTPError(req.full_url, 429, "busy", {"Retry-After": "20"}, None)
        if self.awaiting_readback and method == "syncGetData":
            self.awaiting_readback = False
            if self.readback_fault == "limit":
                raise HTTPError(req.full_url, 429, "busy", {"Retry-After": "37"}, None)
            if self.readback_fault == "interrupt":
                raise KeyboardInterrupt
            if self.readback_fault == "crash":
                raise SystemExit(88)
        if method != "syncPushData":
            return contract.OfflineContract.response(self, req, timeout)

        self.calls.append(method)
        tasks = json.loads(parse_qs(req.data.decode())["tasksJson"][0])
        self.pushes.append([t["taskId"] for t in tasks])
        acks = []
        for task in tasks:
            key = task["taskId"]
            if key in self.reject:
                acks.append(dict(taskId=key, succeed=False))
                continue
            self.version += 1
            self.tasks[key] = dict(task, status="sync", version=self.version)
            acks.append(dict(taskId=key, succeed=True, version=self.version))
            self.awaiting_readback = True
        if self.lose_response:
            # Another device edits a field outside the approved completion change.
            self.version += 1
            self.tasks[FIRST].update(taskDescribe="外部修改", version=self.version)
            raise ConnectionResetError
        return io.BytesIO(json.dumps({"ret": True, "data": {"list": acks}}).encode())

    def submit(self, *command, exit_code=0):
        preview = self.call(*command, "--dry-run")
        return self.call(*command, "--plan-id", preview["plan_id"], "--yes", exit_code=exit_code)

    def complete_pair(self, *, exit_code=0):
        for key, title in ((FIRST, "样稿甲"), (SECOND, "样稿乙")):
            self.tasks[key] = dict(
                taskId=key, taskContent=title, taskDescribe="原描述", complete=False, version=7
            )
        return self.submit("done", FIRST, SECOND, exit_code=exit_code)

    def test_lost_response_does_not_make_external_edit_reversible(self):
        self.lose_response = True
        result = self.complete_pair()
        row = result["results"][0]
        self.assertEqual(self.pushes, [[FIRST, SECOND]])
        self.assertEqual(self.tasks[FIRST]["taskDescribe"], "外部修改")
        self.assertTrue(row["recovered_from_ambiguous"])
        history = {e["id"]: e for e in self.call("history")["entries"]}
        self.assertFalse(history[row["operation_id"]]["verified"])
        refusal = self.call("revert", row["operation_id"], "--dry-run", exit_code=1)
        self.assertEqual(refusal["error"]["code"], "conflict")

    def check_resume_floor(self, fault):
        # Start with two explicit rejections, so both items are safe to resume.
        self.reject = {FIRST, SECOND}
        batch_id = self.complete_pair(exit_code=1)["batch_id"]
        self.reject.clear()
        resume = ("pending", "resume", batch_id)
        preview = self.call(*resume, "--dry-run")
        self.assertEqual(preview["ready"], 2)
        self.readback_fault = fault
        command = (*resume, "--plan-id", preview["plan_id"], "--yes")
        if fault == "crash":
            with self.assertRaises(SystemExit) as stopped:
                cli.entrypoint([*command, "--json"])
            self.assertEqual(stopped.exception.code, 88)
        else:
            result = self.call(*command, exit_code=1)
            self.assertEqual(result["results"][0]["status"], "unverified")
        self.readback_fault = None
        self.assertEqual(self.pushes, [[FIRST, SECOND], [FIRST]])
        # The task matches the target but is newer than the source and older than the ack.
        ack = self.tasks[FIRST]["version"]
        self.assertGreater(ack - 1, 7)
        self.tasks[FIRST]["version"] = ack - 1
        audit = self.call("pending", "reconcile", batch_id, "--yes")
        self.assertEqual([r["status"] for r in audit["results"]], ["blocked", "ready"])
        self.assertFalse(any(e["verified"] for e in self.call("history")["entries"]))
        self.tasks[FIRST]["version"] = ack
        current = self.call(*resume, "--dry-run")
        self.assertEqual([r["status"] for r in current["results"]], ["verified", "ready"])
        self.assertEqual(self.pushes, [[FIRST, SECOND], [FIRST]])

    def test_resume_crash_preserves_ack_floor(self):
        self.check_resume_floor("crash")

    def test_resume_rate_limit_preserves_ack_floor(self):
        self.check_resume_floor("limit")

    def test_pre_push_account_limit_is_retryable_after_review(self):
        # No category or duplicate lookup: the first network call is the account check.
        source = self.home / "input.json"
        source.write_text(json.dumps(["导入甲", "导入乙"]), encoding="utf-8")
        self.precheck_limit = True
        result = self.submit("import", str(source), "--bind-account", exit_code=1)
        self.assertEqual(self.calls, ["getCurrentVersion"])
        self.assertFalse(self.pushes)
        self.assertEqual(result["error"]["code"], "rate_limited")
        self.assertEqual([r["status"] for r in result["results"]], ["failed", "failed"])
        self.assertTrue(all(r["committed"] is False for r in result["results"]))
        self.precheck_limit = False
        resume = ("pending", "resume", result["batch_id"])
        preview = self.call(*resume, "--dry-run")
        self.assertEqual([r["status"] for r in preview["results"]], ["ready", "ready"])
        self.assertFalse(self.pushes)
        submitted = self.call(*resume, "--plan-id", preview["plan_id"], "--yes")
        self.assertEqual(submitted["verified_count"], 2)
        self.assertEqual(self.pushes, [[r["task_id"]] for r in result["results"]])

    def check_mixed_failure(self, fault, code, exit_code):
        self.reject = {FIRST}
        self.readback_fault = fault
        result = self.complete_pair(exit_code=exit_code)
        self.assertEqual(self.pushes, [[FIRST, SECOND]])
        rejected, accepted = result["results"]
        self.assertEqual((rejected["status"], rejected["error"]["code"]), ("failed", "rejected"))
        self.assertIs(rejected["committed"], False)
        self.assertEqual((accepted["status"], accepted["error"]["code"]), ("unverified", code))
        self.assertIs(accepted["committed"], True)
        self.assertEqual(result["error"]["code"], code)
        return result

    def test_readback_rate_limit_takes_priority_over_rejection(self):
        result = self.check_mixed_failure("limit", "rate_limited", 1)
        self.assertEqual(result["error"]["retry_after"], 37)

    def test_readback_interrupt_takes_priority_over_rejection(self):
        self.check_mixed_failure("interrupt", "interrupted", 130)
