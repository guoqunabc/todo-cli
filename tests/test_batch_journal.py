"""虚构任务与临时 PrivateStore，不读取系统凭证或调用云端。"""

from __future__ import annotations

import tempfile
import unittest
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from todo_cli.batch_journal import BatchJournal
from todo_cli.changes import create, remove, update
from todo_cli.credentials import Credentials
from todo_cli.errors import DomainError
from todo_cli.state_store import PrivateStore

API = "https://offline.invalid"
CREDS = Credentials("fictional-journal-secret", 7, "fictional-user")
A, B, C, D = (f"tid_7{code}_1800000000000" for code in ("Alpha1", "Bravo2", "Cedar3", "Delta4"))


def task(key=A, **values):
    return {
        "taskId": key,
        "userId": 7,
        "taskContent": "模拟任务",
        "version": 9,
        "complete": False,
        "status": "sync",
        "delete": False,
        "todoTime": 0,
        **values,
    }


def addition(key=B, **kwargs):
    return create(key, 7, {"taskContent": "Sample", "todoTime": 1000}, **kwargs)


class JournalTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = PrivateStore(Path(tmp.name))
        self.journal = BatchJournal(CREDS, API, self.store)
        self.done = update(task(), {"complete": True}, "完成")

    def states(self, batch, tasks, **kwargs):
        return [r["status"] for r in self.journal.reconcile(batch, tasks, **kwargs)]

    def test_complete_plans_survive_token_rotation_and_use_scoped_lock(self):
        plans = [self.done, addition(source_id=D), remove(task(C))]
        batch = self.journal.create(plans, "batch")
        rotated = BatchJournal(Credentials("new-fictional-secret", 7), API + "/", self.store)
        self.assertEqual(rotated.plans(batch), plans)
        self.assertEqual(rotated.load(batch)["batch_id"], batch)
        with self.journal.lock(batch):
            with self.assertRaises(DomainError), rotated.lock(batch):
                self.fail("第二把同批次锁不应成功")
            self.journal.mark(batch, 0, "in_flight", operation_id="op-123")
            self.journal.mark(batch, 0, "verified")
        self.assertEqual(rotated.load(batch)["items"][0]["operation_id"], "op-123")
        for other in (
            BatchJournal(CREDS, API + "/v2", self.store),
            BatchJournal(Credentials("other-fictional", 8), API, self.store),
        ):
            self.assertEqual(other.list_pending(), [])
            with self.assertRaises(DomainError):
                other.load(batch)
        raw = next(self.store.root.rglob("*.json")).read_text()
        for value in (CREDS.token, CREDS.token_fingerprint, CREDS.user_name, API):
            self.assertNotIn(value, raw)

    def test_list_only_unfinished_without_task_details(self):
        unchanged = update(task(B), {"complete": False})
        batch = self.journal.create([self.done, unchanged], "done")
        later = self.journal.create([addition()], "import")
        summaries = self.journal.list_pending()
        self.assertEqual([s["batch_id"] for s in summaries], [later, batch])
        self.assertEqual(summaries[1]["counts"], {"pending": 1, "unchanged": 1})
        self.assertEqual((summaries[1]["total"], summaries[1]["remaining"]), (2, 1))
        self.assertNotIn("模拟任务", str(summaries))
        self.assertNotIn(A, str(summaries))
        self.journal.mark(batch, 0, "verified")
        self.assertEqual(self.states(batch, []), ["verified", "unchanged"])
        self.assertEqual(self.journal.list_pending(), [summaries[0]])

    def test_retryable_needs_exact_snapshot_including_types_and_other_fields(self):
        for status in ("pending", "failed", "skipped"):
            with self.subTest(status=status):
                batch = self.journal.create([self.done], "done")
                self.journal.mark(batch, 0, status)
                self.assertEqual(self.states(batch, [task()]), ["ready"])
                for tasks in (
                    [],
                    [task(version=10)],
                    [task(taskContent="另一条")],
                    [task(todoTime=False)],
                    [task(delete=True)],
                    [task(taskSort=1)],
                ):
                    self.assertEqual(self.states(batch, tasks, persist=True), ["conflict"])
                self.assertEqual(self.journal.load(batch)["items"][0]["status"], status)
                self.assertEqual(self.states(batch, [task(version=10, complete=True)]), ["verified"])

    def test_ambiguous_status_never_replays_even_when_remote_still_identical(self):
        for status in ("in_flight", "unknown", "unverified", "mismatch"):
            with self.subTest(status=status):
                batch = self.journal.create([self.done, addition()], "batch")
                for index in (0, 1):
                    self.journal.mark(batch, index, status)
                for tasks in ([], [task()], [task(version=10)], [task(complete=True, deleting=True)]):
                    self.assertEqual(self.states(batch, tasks, persist=True), ["blocked", "blocked"])
                with self.assertRaises(DomainError):
                    self.journal.mark(batch, 0, "skipped")
                if status != "in_flight":
                    with self.assertRaises(DomainError):
                        self.journal.mark(batch, 0, "failed")
                live = [
                    task(complete=True, version=10),
                    dict(addition().task, status="sync", version=11),
                ]
                self.assertEqual(self.states(batch, live, persist=True), ["verified", "verified"])
                self.assertEqual(self.states(batch, []), ["verified", "verified"])

    def test_only_new_verifications_persist_in_one_write_and_order_is_stable(self):
        plans = [self.done, remove(task(B)), update(task(C), {"complete": False}), addition(D)]
        batch = self.journal.create(plans, "batch")
        self.journal.mark(batch, 0, "unknown", operation_id="op-example")
        self.journal.mark(batch, 1, "failed")
        live = [task(B, version=11), task(complete=True, version=10)]
        with patch.object(self.store, "write", wraps=self.store.write) as write:
            rows = self.journal.reconcile(batch, live)
            self.assertEqual([r["index"] for r in rows], [0, 1, 2, 3])
            self.assertEqual([r["task_id"] for r in rows], [A, B, C, D])
            self.assertTrue(all(r["reason"] for r in rows))
            self.assertEqual(
                [r["status"] for r in rows], ["verified", "conflict", "unchanged", "ready"]
            )
            write.assert_not_called()
            self.assertEqual(self.journal.reconcile(batch, live, persist=True), rows)
            self.journal.reconcile(batch, live, persist=True)
            write.assert_called_once()
        saved = self.journal.load(batch)["items"]
        self.assertEqual([i["status"] for i in saved], ["verified", "failed", "unchanged", "pending"])
        self.assertEqual(saved[0]["operation_id"], "op-example")

    def test_add_and_copy_prevent_id_source_and_normalized_title_collisions(self):
        for source in (None, A):
            plan = addition(source_id=source)
            batch = self.journal.create([plan], "restore" if source else "import")
            self.assertEqual(self.states(batch, []), ["ready"])
            self.assertEqual(self.states(batch, [task(B, delete=True)]), ["conflict"])
            self.assertEqual(self.states(batch, [task(B)]), ["conflict"])
            same = task(C, taskContent="  sAmple ", todoTime=1000, complete=True)
            self.assertEqual(self.states(batch, [same]), ["conflict"])
            self.assertEqual(self.states(batch, [dict(same, todoTime=2000)]), ["ready"])
            self.assertEqual(self.states(batch, [dict(same, delete=True)]), ["ready"])
            self.assertEqual(
                self.states(batch, [dict(plan.task, version=12, status="sync")]), ["verified"]
            )
            if source:
                self.assertEqual(self.states(batch, [task(A)]), ["conflict"])
                self.assertEqual(self.states(batch, [task(A, delete=True)]), ["ready"])
        batch = self.journal.create([addition(), addition(C)], "import")
        self.assertEqual(self.states(batch, []), ["conflict", "conflict"])
        other = create(C, 7, {"taskContent": "其他"}, source_id=A)
        batch = self.journal.create([addition(source_id=A), other], "restore")
        self.assertEqual(self.states(batch, []), ["conflict", "conflict"])

    def test_delete_requires_reliable_target_and_explicit_tombstone(self):
        batch = self.journal.create([remove(task())], "rm")
        self.assertEqual(self.states(batch, [task()]), ["ready"])
        for live in ([], [task(B)], [task(deleting=True)], [task(version=10)]):
            self.assertEqual(self.states(batch, live), ["conflict"])
        self.journal.mark(batch, 0, "in_flight")
        self.assertEqual(self.states(batch, []), ["blocked"])
        self.assertEqual(self.states(batch, [task(delete=True, version=8)]), ["blocked"])
        self.assertEqual(self.states(batch, [task(delete=True)]), ["blocked"])
        missing_version = task(delete=True)
        del missing_version["version"]
        self.assertEqual(self.states(batch, [missing_version]), ["blocked"])
        self.assertEqual(self.states(batch, [task(delete=True, version=10)]), ["verified"])

    def test_malformed_duplicate_candidate_cannot_enable_an_add(self):
        batch = self.journal.create([addition(), addition(C)], "import")
        self.journal.mark(batch, 0, "unknown")
        live = [{"taskId": B, "userId": 7}]
        self.assertEqual(self.states(batch, live), ["blocked", "conflict"])

    def test_corrupt_file_is_not_listed_as_an_empty_queue_or_overwritten(self):
        batch = self.journal.create([self.done], "done")
        path = next(self.store.root.rglob("*.json"))
        broken = path.read_bytes().replace(b'"pending"', b'"verified"')
        path.write_bytes(broken)
        with self.assertRaises(DomainError):
            self.journal.list_pending()
        with self.assertRaises(DomainError):
            self.journal.mark(batch, 0, "verified")
        self.assertEqual(path.read_bytes(), broken)

    def test_reject_invalid_indices_transitions_and_snapshot(self):
        batch = self.journal.create([self.done], "done")
        for index, status in (
            (-1, "failed"),
            (1, "unknown"),
            (False, "verified"),
            (0, "conflict"),
            (0, "ready"),
            (0, "unchanged"),
        ):
            with self.assertRaises(DomainError):
                self.journal.mark(batch, index, status)
        for tasks in ([task(userId=8)], [task(), task()], [{}], None):
            with self.assertRaises(DomainError):
                self.journal.reconcile(batch, tasks)
        with self.assertRaises(DomainError):
            self.journal.mark(batch, 0, "in_flight", operation_id=CREDS.token)
        self.assertEqual(self.states(batch, [task()]), ["ready"])
        self.journal.mark(batch, 0, "in_flight")
        self.journal.mark(batch, 0, "failed")  # 调用方已确认服务端拒绝写入。
        self.assertEqual(self.states(batch, [task()]), ["ready"])
        self.journal.mark(batch, 0, "verified")
        with self.assertRaises(DomainError):
            self.journal.mark(batch, 0, "pending")

    def test_reject_credentials_and_invalid_plans_before_writing(self):
        for before in (
            task(userId=8),
            task(delete=True),
            task(version=True),
            task(version=None),
            task(extra=[{"Access-Token": "fictional"}]),
            task(extra={"authorization": "x"}),
            task(taskDescribe="prefix " + CREDS.token),
            task(taskSort=float("nan")),
        ):
            with self.assertRaises(DomainError):
                self.journal.create([remove(before)], "rm")
        for plans in (
            [],
            [self.done, self.done],
            [addition(source_id=B)],
            [create(B, 8, {"taskContent": "模拟"})],
            [update(task(), {"delete": True})],
            [update(task(), {"snowAssess": 6})],
            [update(task(), {"reminderTime": -1})],
            [update(task(), {"complete": 1})],
            [update(task(), {"standbyStr2": "无效"})],
            [replace(self.done, source_id=B)],
        ):
            with self.assertRaises(DomainError):
                self.journal.create(plans, "batch")
        self.assertEqual(self.store.keys(""), [])

    def test_revalidate_untrusted_plans_even_with_valid_store_checksum(self):
        batch = self.journal.create([self.done, addition(), remove(task(C))], "batch")
        (key,) = self.store.keys("")
        original = self.journal.load(batch)
        for mutate in (
            lambda d: d.update(user_id=8),
            lambda d: d.update(api_hash="different"),
            lambda d: d.update(schema_version=True),
            lambda d: d.update(batch_id="../other"),
            lambda d: d["items"][0].update(status="ready"),
            lambda d: d["items"][0]["task"].update(deleting=True),
            lambda d: d["items"][0]["expected"].update(deleting=True),
            lambda d: d["items"][0]["task"].update(taskId=D),
            lambda d: d["items"][0]["task"].update(complete=1),
            lambda d: d["items"][1]["task"].update(standbyStr4="hidden"),
            lambda d: d["items"][1]["task"].update(version=1),
            lambda d: d["items"][1]["task"].update(userId=8),
            lambda d: d["items"][2]["task"].update(deleting=1),
            lambda d: d["items"][2].update(before=None),
        ):
            data = deepcopy(original)
            mutate(data)
            self.store.write(key, data)
            with self.assertRaises(DomainError):
                self.journal.plans(batch)
        with self.assertRaises(DomainError):
            self.journal.load("../invalid")
