"""快照缓存的账号隔离、格式升级和原子权限测试。"""

from __future__ import annotations

import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from todo_cli.cache import CACHE_SCHEMA_VERSION, SnapshotCache
from todo_cli.credentials import Credentials


class SnapshotCacheTest(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.path = Path(self.temp_dir.name) / "snapshot.json"
        self.credentials = Credentials("token-a", 1001, "A", "test")
        self.cache = SnapshotCache(self.credentials, "https://example.test", self.path)

    def test_save_is_private_atomic_and_readable(self):
        tasks = [{"taskId": "t1", "taskContent": "中文任务"}]

        self.cache.save(7, tasks)

        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
        payload = json.loads(self.path.read_text())
        self.assertEqual(payload["schema_version"], CACHE_SCHEMA_VERSION)
        self.assertEqual(payload["user_id"], 1001)
        self.assertEqual(payload["tasks"], tasks)
        self.assertNotIn("token-a", self.path.read_text())
        self.assertEqual(self.cache.load(7), tasks)

    def test_same_version_from_different_account_is_cache_miss(self):
        self.cache.save(7, [{"taskId": "owner-a"}])
        other = SnapshotCache(
            Credentials("token-b", 2002, "B", "test"),
            "https://example.test",
            self.path,
        )

        self.assertIsNone(other.load(7))

    def test_token_rotation_invalidates_old_snapshot(self):
        self.cache.save(7, [{"taskId": "old-token"}])
        rotated = SnapshotCache(
            Credentials("token-new", 1001, "A", "test"),
            "https://example.test",
            self.path,
        )

        self.assertIsNone(rotated.load(7))

    def test_legacy_cache_is_miss_and_permission_is_tightened(self):
        self.path.write_text(json.dumps({"server_version": 7, "tasks": []}))
        os.chmod(self.path, 0o644)

        self.assertIsNone(self.cache.load(7))
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)

    def test_failed_replace_preserves_existing_cache(self):
        self.cache.save(1, [{"taskId": "old"}])
        old_contents = self.path.read_text()

        with mock.patch("todo_cli.cache.os.replace", side_effect=OSError("boom")):
            with self.assertRaises(OSError):
                self.cache.save(2, [{"taskId": "new"}])

        self.assertEqual(self.path.read_text(), old_contents)
        leftovers = list(self.path.parent.glob(".snapshot.json.*.tmp"))
        self.assertEqual(leftovers, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
