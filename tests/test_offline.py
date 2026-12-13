"""只使用虚构凭证和临时缓存，禁止访问云端服务。"""

import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from todo_cli.cache import CATEGORY_CACHE_TTL, SnapshotCache
from todo_cli.credentials import Credentials
from todo_cli.offline import OfflineCacheError, OfflineService

NOW = 1_800_000_000.5
TASK = {"taskId": "one", "userId": 1, "todoTime": 1_800_000_000_000}
CATEGORY = {"categoryId": 5, "categoryName": "工作"}


class OfflineServiceTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "cache" / "snapshot.json"
        self.creds = Credentials("fake-offline-token", 1)
        self.cache = SnapshotCache(self.creds, "https://example.test/", self.path)
        self.service = SimpleNamespace(cache=self.cache)
        clock = mock.patch("time.time", return_value=NOW)
        self.clock = clock.start()
        self.addCleanup(clock.stop)
        network = mock.patch("urllib.request.urlopen", side_effect=AssertionError("network"))
        self.network = network.start()
        self.addCleanup(network.stop)
        self.addCleanup(self.network.assert_not_called)

    def test_read_only_snapshot_and_metadata(self):
        tasks = [TASK, {"taskId": "two", "userId": "1", "todoTime": None}, {"taskId": "three"}]
        self.cache.save(7, tasks)
        self.cache.save_categories([CATEGORY])
        self.clock.return_value += 10.75
        with (
            mock.patch("os.fchmod", side_effect=AssertionError("chmod")),
            mock.patch.object(self.cache, "_write", side_effect=AssertionError("write")),
        ):
            offline = OfflineService(self.service)
            self.assertIs(offline.credentials, self.creds)
            self.assertEqual(
                offline.metadata, {"saved_at": NOW, "age_seconds": 10, "server_version": 7}
            )
            self.assertEqual(offline.snapshot_fetch(), tasks)
            self.assertEqual(offline.categories(refresh=True, persist=True), {5: CATEGORY})
            self.assertIsNone(offline.last_cache_warning)
        self.path.unlink()
        self.assertEqual(offline.snapshot_fetch(), tasks)
        self.assertFalse(hasattr(offline, "client"))
        self.assertFalse(hasattr(offline, "mutate"))

    def test_missing_invalid_and_legacy_snapshot(self):
        with self.assertRaises(OfflineCacheError):
            OfflineService(self.service)
        self.assertFalse(self.path.parent.exists())
        self.cache.save(0, [])
        self.assertEqual(OfflineService(self.service).snapshot_fetch(), [])
        data = json.loads(self.path.read_text())
        del data["saved_at"]
        self.path.write_text(json.dumps(data))
        self.assertEqual(self.cache.load(0), [])  # 在线仍按服务端版本读取旧缓存。
        for content in (self.path.read_text(), "{", "null", "[]"):
            with self.subTest(content=content), self.assertRaises(OfflineCacheError):
                self.path.write_text(content)
                OfflineService(self.service)

    def test_identity_schema_time_version_and_task_validation(self):
        self.cache.save(7, [TASK])
        original = json.loads(self.path.read_text())
        for key, values in {
            "schema_version": [2.0, 99],
            "user_id": [True, 2, "1"],
            "token_fingerprint": [None, "rotated"],
            "api_base": ["https://other.test"],
            "server_version": [True, -1, 1.5, None],
            "saved_at": [True, 0, -1, NOW + 1, NOW * 1000, "100", float("nan"), float("inf")],
            "tasks": [None, [{}], [TASK, TASK], [{"taskId": " "}]],
        }.items():
            for value in values:
                with self.subTest(key=key, value=value), self.assertRaises(OfflineCacheError):
                    self.path.write_text(json.dumps({**original, key: value}))
                    OfflineService(self.service)
        for uid in (True, 1.0, None, 2, "01", "2"):
            with self.subTest(uid=uid), self.assertRaises(OfflineCacheError):
                self.cache.save(7, [TASK, {"taskId": "other", "userId": uid, "delete": True}])
                OfflineService(self.service)

    def test_missing_identity_and_ambiguous_json_fail_closed(self):
        with self.assertRaises(OfflineCacheError):
            OfflineService(SimpleNamespace())
        for creds, api in (
            (Credentials("", 1), "api"),
            (Credentials("fake", 0), "api"),
            (self.creds, ""),
        ):
            cache = SnapshotCache(creds, api, self.path)
            cache.save(0, [])
            with self.assertRaises(OfflineCacheError):
                OfflineService(SimpleNamespace(cache=cache))
        self.cache.save(1, [TASK])
        original = self.path.read_text()
        for prefix in ('"user_id":2,', '"score":1e999,'):
            self.path.write_text("{" + prefix + original[1:])
            with self.assertRaises(OfflineCacheError):
                OfflineService(self.service)

    def test_invalid_task_dates_fail_before_query(self):
        for key in ("todoTime", "reminderTime", "createTime", "updateTime", "completeTime", "syncTime"):
            for value in (False, -1, 1.5, "date", 10**100):
                with self.subTest(key=key, value=value), self.assertRaises(OfflineCacheError):
                    self.cache.save(1, [{**TASK, key: value}])
                    OfflineService(self.service)

    def test_unsafe_paths_rejected_before_read_without_repair(self):
        self.cache.save(1, [TASK])
        directory = self.path.parent
        with mock.patch("json.load", side_effect=AssertionError("unsafe read")):
            for path, mode, restore in ((self.path, 0o644, 0o600), (directory, 0o777, 0o700)):
                path.chmod(mode)
                with self.assertRaises(OfflineCacheError):
                    OfflineService(self.service)
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), mode)
                path.chmod(restore)
            target = self.path.rename(directory / "real")
            for link in (os.link, os.symlink):
                link(target, self.path)
                with self.assertRaises(OfflineCacheError):
                    OfflineService(self.service)
                self.path.unlink()
            target.rename(self.path)
            moved = directory.rename(directory.with_name("real-cache"))
            directory.symlink_to(moved)
            with self.assertRaises(OfflineCacheError):
                OfflineService(self.service)

    def test_expired_categories_allowed_only_for_matching_identity(self):
        self.cache.save(7, [TASK])
        self.cache.save_categories([CATEGORY])
        self.clock.return_value += CATEGORY_CACHE_TTL
        offline = OfflineService(self.service)
        self.assertEqual(offline.categories(), {5: CATEGORY})
        self.assertIn("已过期", offline.last_cache_warning)
        self.assertEqual(offline.snapshot_fetch(), [TASK])
        self.assertIn("已过期", offline.last_cache_warning)
        path = self.cache.categories_path
        original = json.loads(path.read_text())
        for patch in (
            {"user_id": 2},
            {"token_fingerprint": "different"},
            {"api_base": "other"},
            {"schema_version": 0},
            {"categories": [{}]},
            {"saved_at": self.clock.return_value + 1},
        ):
            with self.subTest(patch=patch):
                path.write_text(json.dumps({**original, **patch}))
                self.assertEqual(offline.categories(), {})
                self.assertIn("不可用", offline.last_cache_warning)

    def test_missing_and_unsafe_categories_degrade_without_touching_files(self):
        self.cache.save(1, [TASK])
        offline = OfflineService(self.service)
        self.assertEqual(offline.categories(), {})
        self.assertIn("分类", offline.last_cache_warning)
        self.cache.save_categories([])
        self.assertEqual(offline.categories(), {})
        self.assertIsNone(offline.last_cache_warning)
        self.cache.save_categories([CATEGORY])
        path = self.cache.categories_path
        path.chmod(0o640)
        self.assertEqual(offline.categories(), {})
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o640)
        path.chmod(0o600)
        moved = path.rename(path.with_name("real-categories"))
        path.symlink_to(moved)
        self.assertEqual(offline.categories(refresh=True, persist=False), {})
        self.assertIn("分类", offline.last_cache_warning)
        self.assertEqual(offline.snapshot_fetch(), [TASK])
