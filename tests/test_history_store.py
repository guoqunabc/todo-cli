"""本地历史与备份的离线回归，只使用临时目录和测试账号。"""

from __future__ import annotations

import hashlib
import json
import os
import stat
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

from todo_cli.credentials import Credentials
from todo_cli.errors import DomainError
from todo_cli.history import HistoryStore


class HistoryStoreTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "store"
        self.creds = Credentials("secret-for-offline-tests", 7, "private-name")
        self.base = "https://example.test"
        self.store = HistoryStore(self.creds, self.base, self.root)
        self.task = {"taskId": "a", "userId": 7, "taskContent": "日程", "extra": [None, 1.25]}
        self.other = {"taskId": "b"}

    def path(self, identifier):
        (path,) = self.root.rglob(identifier + ".json")
        return path

    def test_empty_read_does_not_create_directories(self):
        self.assertEqual(self.store.list_entries(), [])
        self.assertEqual(self.store.list_backups(), [])
        self.assertFalse(self.root.exists())

    def test_history_order_filter_and_independent_snapshots(self):
        a = self.store.record(None, self.task, "add")
        changed = dict(self.task, complete=True)
        b = self.store.record(self.task, changed, "done", verified=False)
        c = self.store.record(None, self.other, "add")
        changed.clear()
        self.assertEqual([e["id"] for e in self.store.list_entries()], [c, b, a])
        self.assertEqual(self.store.list_entries(1, "a"), [self.store.get(b)])
        self.assertEqual(self.store.list_entries(0), [])
        self.assertEqual(self.store.list_entries(task_id="missing"), [])
        self.assertEqual(self.store.get(b)["before"], self.task)
        self.assertTrue(self.store.get(b)["after"]["complete"])
        self.assertFalse(self.store.get(b)["verified"])
        self.assertTrue(self.store.get(a)["verified"])
        self.assertIsNone(self.store.get(a)["before"])
        for limit in (-1, False, 1.5):
            with self.assertRaises(DomainError):
                self.store.list_entries(limit)

    def test_finalize_preserves_metadata_and_rejects_rewrites(self):
        op = self.store.record(self.task, self.task, "edit", verified=False)
        pending = self.store.get(op)
        after = dict(self.task, version=3)
        self.store.finalize(op, after, verified=False)
        self.assertEqual(self.store.get(op), {**pending, "after": after})
        self.store.finalize(op, after, verified=True)
        final = {**pending, "after": after, "verified": True}
        with self.assertRaises(DomainError):
            self.store.finalize(op, self.task, verified=False)
        self.assertEqual(self.store.list_entries(), [final])

    def test_finalize_rejects_mismatch_even_for_new_task(self):
        op = self.store.record(None, self.task, "add", verified=False)
        for after, flag in [(self.other, True), (dict(self.task, userId=8), True), (self.task, 1)]:
            with self.assertRaises(DomainError):
                self.store.finalize(op, after, verified=flag)
        self.assertFalse(self.store.get(op)["verified"])
        self.assertEqual(self.store.get(op)["after"], self.task)

    def test_concurrent_finalize_only_verifies_once(self):
        op = self.store.record(None, self.task, "add", verified=False)

        def finish(version):
            try:
                self.store.finalize(op, dict(self.task, version=version), verified=True)
                return version
            except DomainError:
                return None

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(finish, [1, 2]))
        self.assertEqual(results.count(None), 1)
        self.assertIn(self.store.get(op)["after"]["version"], results)

    def test_backups_metadata_and_contents(self):
        tasks = [self.task, self.other]
        first = self.store.backup(tasks)
        second = self.store.backup([])
        items = self.store.list_backups()
        self.assertEqual([(b["id"], b["count"]) for b in items], [(second, 0), (first, 2)])
        self.assertEqual(set(items[0]), {"id", "count", "created_at"})
        self.assertIsInstance(items[0]["created_at"], int)
        self.assertEqual(self.store.load_backup(first), tasks)
        self.assertEqual(self.store.load_backup(second), [])

    def test_private_permissions_and_no_credentials_on_disk(self):
        self.store.record(None, self.task, "add")
        self.store.backup([self.task])
        for path in [self.root, *self.root.rglob("*")]:
            mode = stat.S_IMODE(path.stat().st_mode)
            self.assertEqual(mode, 0o700 if path.is_dir() else 0o600)
            data = str(path) + (path.read_text() if path.is_file() else "")
            for secret in (self.creds.token, self.creds.token_fingerprint, self.creds.user_name):
                self.assertNotIn(secret, data)

    def test_rotation_survives_but_account_and_api_are_isolated(self):
        op = self.store.record(None, self.task, "add")
        backup = self.store.backup([self.task])
        rotated = HistoryStore(Credentials("rotated", 7), self.base + "/", self.root)
        self.assertEqual(rotated.get(op), self.store.get(op))
        self.assertEqual(rotated.load_backup(backup), [self.task])
        original = self.path(backup).read_bytes()
        for other in (
            HistoryStore(Credentials("other", 8), self.base, self.root),
            HistoryStore(self.creds, self.base + "/other", self.root),
        ):
            self.assertEqual(other.list_entries(), [])
            self.assertEqual(other.list_backups(), [])
            with self.assertRaises(DomainError):
                other.get(op)
            with self.assertRaises(DomainError):
                other.load_backup(backup)
            # 跨目录复制的文件有合法校验和，也必须拒绝。
            target = self.path(other.backup([])).parent / (backup + ".json")
            target.write_bytes(original)
            target.chmod(0o600)
            with self.assertRaises(DomainError):
                other.load_backup(backup)

    def test_invalid_ids_missing_and_wrong_kind(self):
        op = self.store.record(None, self.task, "add")
        backup = self.store.backup([])
        for identifier in ("", "../" + op, str(self.path(op)), "..", op + "\x00", op + "\n", None, 1):
            for method in (self.store.get, self.store.load_backup):
                with self.assertRaises(DomainError):
                    method(identifier)
        with self.assertRaises(DomainError):
            self.store.get(backup)
        with self.assertRaises(DomainError):
            self.store.load_backup(op)
        self.path(op).unlink()
        with self.assertRaises(DomainError):
            self.store.get(op)

    def test_rejects_invalid_payloads_before_publishing(self):
        for invalid in (
            None,
            {},
            {"taskId": " "},
            {"taskId": 2},
            {"taskId": "a\n"},
            dict(self.task, userId=True),
            dict(self.task, userId=8),
            dict(self.task, extra={"token": "hidden"}),
            dict(self.task, taskContent="secret: " + self.creds.token),
            dict(self.task, extra={1: 2}),
            dict(self.task, extra=(1,)),
            dict(self.task, extra=float("nan")),
            dict(self.task, extra="\ud800"),
        ):
            with self.assertRaises(DomainError):
                self.store.record(None, invalid, "add")
            with self.assertRaises(DomainError):
                self.store.backup([invalid])
        for tasks in ([self.task, self.task], {}, None):
            with self.assertRaises(DomainError):
                self.store.backup(tasks)
        with self.assertRaises(DomainError):
            self.store.record(self.other, self.task, "edit")
        with self.assertRaises(DomainError):
            self.store.record(None, self.task, " ")
        with self.assertRaises(DomainError):
            self.store.record(None, self.task, "edit", verified=1)
        self.assertEqual(self.store.list_entries(), [])
        self.assertEqual(self.store.list_backups(), [])

    def test_corruption_is_not_silently_skipped(self):
        op = self.store.record(None, self.task, "add")
        path = self.path(op)
        raw = path.read_bytes()
        for bad in (
            b"{",
            b"\xff",
            b"[]",
            raw.replace(b'"add"', b'"del"'),
            b'{"action":"edit",' + raw[1:],
        ):
            path.write_bytes(bad)
            with self.assertRaises(DomainError):
                self.store.get(op)
            with self.assertRaises(DomainError):
                self.store.list_entries()

    def test_revalidates_tasks_even_with_correct_checksum(self):
        backup = self.store.backup([self.task])
        path = self.path(backup)
        data = json.loads(path.read_bytes())
        del data["sha256"]

        def encode(item):
            return json.dumps(item, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()

        for tasks in ([self.task, self.task], [dict(self.task, userId=9)]):
            data["tasks"] = tasks
            path.write_bytes(encode({**data, "sha256": hashlib.sha256(encode(data)).hexdigest()}))
            with self.assertRaises(DomainError):
                self.store.load_backup(backup)
            with self.assertRaises(DomainError):
                self.store.list_backups()

    def test_rejects_permissions_links_and_special_files(self):
        backup = self.store.backup([])
        path = self.path(backup)
        path.chmod(0o644)
        with self.assertRaises(DomainError):
            self.store.load_backup(backup)
        path.chmod(0o600)
        target = self.root / "target"
        path.rename(target)
        os.link(target, path)
        with self.assertRaises(DomainError):
            self.store.load_backup(backup)
        path.unlink()
        path.symlink_to(target)
        with self.assertRaises(DomainError):
            self.store.load_backup(backup)
        path.unlink()
        os.mkfifo(path, 0o600)
        with self.assertRaises(DomainError):
            self.store.load_backup(backup)

    def test_rejects_insecure_directory_and_symlink_ancestor(self):
        self.root.mkdir(mode=0o700)
        self.root.chmod(0o755)
        with self.assertRaises(DomainError):
            self.store.backup([])
        self.root.chmod(0o700)
        link = self.root.parent / "link"
        link.symlink_to(self.root, target_is_directory=True)
        for root in (link, link / "subdir"):
            with self.assertRaises(DomainError):
                HistoryStore(self.creds, self.base, root).backup([])
        self.assertEqual(list(self.root.iterdir()), [])

    def test_failed_replace_keeps_pending_record_and_no_temp_file(self):
        op = self.store.record(None, self.task, "add", verified=False)
        path = self.path(op)
        before = path.read_bytes()
        with mock.patch("todo_cli.history.os.replace", side_effect=OSError("failure")):
            with self.assertRaises(DomainError):
                self.store.finalize(op, dict(self.task, version=1), verified=True)
            with self.assertRaises(DomainError):
                self.store.backup([self.task])
        self.assertEqual(before, path.read_bytes())
        self.assertEqual(list(self.root.rglob("*.tmp")), [])
        self.assertEqual(self.store.list_backups(), [])


if __name__ == "__main__":
    unittest.main()
