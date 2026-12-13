"""Ordinary write plans use only the caller's in-memory service identity and changes."""

from __future__ import annotations

import unittest
from copy import deepcopy
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import patch

from todo_cli import plan
from todo_cli.changes import create, remove, update
from todo_cli.errors import ConflictError, InputError


def service(uid=42, base="https://api.example.invalid"):
    return SimpleNamespace(
        credentials=SimpleNamespace(user_id=uid), client=SimpleNamespace(api_base=base)
    )


def args(cmd="done", **options):
    return SimpleNamespace(**{"cmd": cmd, "batch_size": 5, **options})


class PlanTest(unittest.TestCase):
    def setUp(self):
        self.service = service()
        self.task = {
            "taskId": "tid_42Ab3dE6_1900000000000",
            "taskContent": "测试任务",
            "version": 17,
            "complete": False,
        }
        self.change = update(self.task, {"complete": True})
        self.plans = [self.change]

    def test_preview_and_confirmation_are_stateless(self):
        original = deepcopy(self.plans)
        preview = args(dry_run=True, json=True, task_id=["Ab3dE6"], bind_account=True)
        with (
            patch("builtins.open", side_effect=AssertionError("unexpected file access")),
            patch("todo_cli.changes.time.time", return_value=100),
        ):
            digest = plan.check(self.service, self.plans, preview)
            self.assertRegex(digest, r"^[0-9a-f]{24}$")
            submit = args(yes=True, plan_id=digest, task_id=[self.change.id], expect_version=17)
            rebuilt = update(dict(reversed(self.task.items())), {"complete": True})
            self.assertEqual(plan.check(service(), [rebuilt], submit), digest)
        self.assertEqual(original, self.plans)

    def test_scope_is_account_and_normalized_api_not_session(self):
        digest = plan.fingerprint(self.service, self.plans, args())
        same = service(base="https://api.example.invalid/")
        same.credentials.token = "different-test-session"
        self.assertEqual(plan.fingerprint(same, self.plans, args()), digest)
        for other in (service(43), service(base="https://other.example.invalid")):
            with self.assertRaises(ConflictError):
                plan.check(other, self.plans, args(plan_id=digest))

    def test_order_scope_and_noops_are_bound(self):
        unchanged = update(dict(self.task, taskId="other", complete=True), {"complete": True})
        plans = [self.change, unchanged]
        digest = plan.fingerprint(self.service, plans, args())
        for changed in (plans[::-1], self.plans, [unchanged], [], plans + [unchanged]):
            with self.assertRaises(ConflictError):
                plan.check(self.service, changed, args(plan_id=digest))

    def test_full_id_version_reviewed_values_and_payload_are_bound(self):
        original = update(self.task, {"taskContent": "改名"})
        digest = plan.fingerprint(self.service, [original], args("update"))
        for changed in (
            update(dict(self.task, taskId="tid_42Ab3dE6_1900000000001"), original.expected),
            update(dict(self.task, version=18), original.expected),
            update(dict(self.task, taskContent="另一标题"), original.expected),
            replace(original, expected={"taskContent": "其他目标"}),
            replace(original, task=dict(original.task, taskContent="其他目标")),
            replace(original, action="另一操作"),
            replace(original, source_id="other"),
        ):
            with self.assertRaises(ConflictError):
                plan.check(self.service, [changed], args("update", plan_id=digest))

    def test_delete_flags_are_bound_but_generated_update_time_is_not(self):
        change = remove(self.task)
        options = args("rm", batch_size=1)
        digest = plan.fingerprint(self.service, [change], options)
        for field in ("status", "delete", "deleting", "updateTime"):
            altered = change.task.copy()
            del altered[field]
            actual = plan.fingerprint(self.service, [replace(change, task=altered)], options)
            self.assertEqual(actual == digest, field == "updateTime")

    def test_bound_add_and_import_ignore_generated_fields_only(self):
        fields = {"taskContent": "样稿", "todoTime": 1000, "reminderTime": 2000}
        with patch("todo_cli.changes.time.time", return_value=1):
            preview = create("preview-1", 42, fields)
        actual = create("generated", 42, fields)
        for cmd in ("add", "import"):
            digest = plan.fingerprint(self.service, [preview], args(cmd, dry_run=True))
            submit = args(cmd, plan_id=digest, yes=True)
            self.assertEqual(plan.check(self.service, [actual], submit), digest)
            for key in ("todoTime", "reminderTime", "standbyInt1", "snowAssess"):
                changed = create("generated", 42, dict(fields, **{key: 3}))
                with self.assertRaises(ConflictError):
                    plan.check(self.service, [changed], submit)
            with self.assertRaises(ConflictError):
                plan.check(self.service, [actual], args(cmd, plan_id=digest, check_duplicate=True))

    def test_command_subcommand_and_risk_options_are_bound(self):
        for preview, submit in (
            (args("done"), args("undo")),
            (args("sub", action="done"), args("sub", action="undo")),
            (args("done"), args("done", batch_size=1)),
            (args("postpone"), args("postpone", overdue=True)),
            (args("update", keep_reminder=True), args("update", shift_reminder=True)),
            (args("rm", batch_size=1), args("rm", batch_size=1, force=True)),
        ):
            submit.plan_id = plan.fingerprint(self.service, self.plans, preview)
            with self.subTest(command=preview.cmd), self.assertRaises(ConflictError):
                plan.check(self.service, self.plans, submit)

    def test_unbound_preview_or_missing_version_cannot_match_a_supplied_id(self):
        offline = create("preview-1", 0, {"taskContent": "样稿"})
        invalid = update(dict(self.task, version=None), {"complete": True})
        for scope, changes, cmd in (
            (None, [offline], "add"), (None, [offline], "import"),
            (service(), [invalid], "done"), (service(base=""), self.plans, "done"),
        ):
            self.assertIsNone(plan.check(scope, changes, args(cmd, dry_run=True)))
            with self.assertRaises(ConflictError):
                plan.check(scope, changes, args(cmd, plan_id="approved"))

    def test_no_prefix_empty_or_malformed_approval(self):
        digest = plan.fingerprint(self.service, self.plans, args())
        for supplied in ("", digest[:-1], digest + " ", "无效"):
            with self.assertRaises(ConflictError):
                plan.check(self.service, self.plans, args(plan_id=supplied))

    def test_nonfinite_payload_is_not_fingerprinted(self):
        with self.assertRaises(InputError):
            plan.fingerprint(self.service, [update(self.task, {"taskSort": float("nan")})], args())
