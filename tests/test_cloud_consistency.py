"""离线校验云端协议、写后核验和两种缓存。"""

import json
import os
import stat
import tempfile
import unittest
from http.client import BadStatusLine, HTTPException
from pathlib import Path
from unittest import mock

from todo_cli.cache import CATEGORY_CACHE_TTL, SnapshotCache
from todo_cli.client import (
    AmbiguousWriteError,
    ApiError,
    AuthError,
    ProtocolError,
    TodoClient,
    TransportError,
)
from todo_cli.credentials import Credentials
from todo_cli.domain import (
    MutationRejectedError,
    SnapshotConsistencyError,
    TodoService,
    WriteOutcomeUnknownError,
)

TASK = {"taskId": "t1"}
ACK = dict(TASK, succeed=True, version=8)
CATEGORY = {"categoryId": 5, "categoryName": "工作"}
INVALID_TASKS = (
    [{}],
    [{"taskId": ""}],
    [{"taskId": " \t"}],
    [{"taskId": "t1 "}],
    [{"taskId": 1}],
    [TASK, TASK],
)


class CloudConsistencyTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "snapshot.json"
        self.creds = Credentials("fake-secret", 1, source="test")
        self.client = TodoClient(
            self.creds, "https://example.test", sleeper=mock.Mock(), retry_notifier=None
        )
        self.cache = SnapshotCache(self.creds, self.client.api_base, self.path)
        self.service = TodoService(self.creds, self.client, self.cache)
        patcher = mock.patch("todo_cli.client.urllib.request.urlopen")
        self.open = patcher.start()
        self.addCleanup(patcher.stop)
        self.open.side_effect = AssertionError("unexpected network request")

    @staticmethod
    def response(payload):
        response = mock.MagicMock()
        response.__enter__.return_value.read.return_value = json.dumps(payload).encode()
        return response

    def test_bad_envelopes_are_not_rejections_or_successes(self):
        for payload in (
            None,
            {},
            {"code": 100},
            {"ret": 1, "data": {}},
            {"ret": "false"},
            {"ret": True},
            {"ret": False},
            {"ret": False, "code": True},
            {"ret": True, "code": "0", "data": {}},
            {"ret": False, "code": 1, "msg": []},
        ):
            with self.subTest(payload=payload):
                self.open.side_effect = [self.response(payload), self.response(payload)]
                with self.assertRaises(ProtocolError):
                    self.client.get_current_version()
                with self.assertRaises(AmbiguousWriteError):
                    self.client.push_tasks([TASK])
        with self.assertRaises(AuthError):
            self.client._unwrap({"ret": False, "code": 100}, "/test")
        with self.assertRaises(ApiError) as error:
            self.client._unwrap({"ret": False, "code": 5, "msg": "private"}, "/test")
        self.assertIs(type(error.exception), ApiError)
        self.assertNotIn("private", str(error.exception))

    def test_transport_errors_retry_only_reads_and_do_not_print_response(self):
        for error in (OSError("secret"), HTTPException("secret"), BadStatusLine("secret")):
            with self.subTest(error=type(error)):
                self.open.reset_mock()
                self.open.side_effect = error
                with self.assertRaises(TransportError) as read:
                    self.client.get_current_version()
                self.assertEqual(self.open.call_count, 3)
                with self.assertRaises(AmbiguousWriteError) as write:
                    self.client.push_tasks([TASK])
                self.assertEqual(self.open.call_count, 4)
                for exc in (read.exception, write.exception):
                    self.assertNotIn("secret", str(exc))

    def test_invalid_version_and_task_ids_are_rejected(self):
        with mock.patch.object(self.client, "request") as request:
            for version in (False, True, -1, 1.0, "1"):
                request.return_value = {"maxVersion": version}
                with self.assertRaises(ProtocolError):
                    self.client.get_current_version()
            request.return_value = {"maxVersion": 0}
            self.assertEqual(self.client.get_current_version(), 0)
            for tasks in INVALID_TASKS:
                request.return_value = {"list": tasks}
                with self.assertRaises(ProtocolError):
                    self.client.get_tasks()

    def test_malformed_ack_reconciles_without_replay(self):
        for acks in (
            None,
            [],
            [ACK, ACK],
            [ACK, dict(ACK, taskId="other")],
            [TASK],
            [dict(TASK, succeed=True)],
            [dict(ACK, succeed=0)],
            [dict(ACK, succeed=1)],
            [dict(ACK, succeed="false")],
            [dict(ACK, version=False)],
            [dict(ACK, version=-1)],
        ):
            with self.subTest(acks=acks):
                self.open.side_effect = [self.response({"ret": True, "data": {"list": acks}})]
                with self.assertRaises(AmbiguousWriteError):
                    self.client.push_tasks([TASK])
                with (
                    mock.patch.object(self.client, "push_tasks", return_value=acks) as push,
                    mock.patch.object(self.service, "snapshot_full", return_value=[TASK]),
                ):
                    outcome = self.service.mutate(TASK, lambda tasks: TASK in tasks)
                self.assertTrue(outcome.recovered_from_ambiguous)
                push.assert_called_once()

    def test_explicit_rejection_is_private_and_final(self):
        rejection = dict(TASK, succeed=False, message="private")
        with mock.patch.object(self.client, "push_tasks", return_value=[rejection]):
            with self.assertRaises(MutationRejectedError) as error:
                self.service.mutate(TASK, lambda _: True)
        self.assertNotIn("private", str(error.exception))
        self.assertNotIn("private", error.exception.hint)

    def test_invalid_snapshot_cannot_confirm_delete(self):
        verify = mock.Mock(return_value=True)
        self.client.push_tasks = mock.Mock(side_effect=AmbiguousWriteError("lost"))
        self.client.get_current_version = mock.Mock(return_value=10)
        for tasks in INVALID_TASKS:
            self.client.get_tasks = mock.Mock(return_value=tasks)
            with self.assertRaises(WriteOutcomeUnknownError):
                self.service.mutate(dict(TASK, delete=True), verify)
        verify.assert_not_called()
        self.assertFalse(self.path.exists())

    def test_stale_snapshot_cannot_verify_a_confirmed_write(self):
        self.client.push_tasks = mock.Mock(return_value=[ACK])
        self.client.get_tasks = mock.Mock(return_value=[])
        self.client.get_current_version = mock.Mock(return_value=7)
        self.cache.save(7, [TASK])
        verify = mock.Mock(return_value=True)
        result = self.service.mutate(TASK, verify)
        self.assertFalse(result.verified)
        self.assertIn("云端已提交", result.warning)
        self.assertFalse(self.path.exists())
        verify.assert_not_called()
        self.client.push_tasks.assert_called_once()

    def test_delayed_replica_catches_up_before_verification(self):
        self.client.push_tasks = mock.Mock(return_value=[ACK])
        self.client.get_current_version = mock.Mock(side_effect=[7, 7, 8, 8])
        self.client.get_tasks = mock.Mock(side_effect=[[], [], [TASK]])
        result = self.service.mutate(TASK, lambda tasks: tasks == [TASK])
        self.assertTrue(result.verified)
        self.assertEqual(self.cache.load(8), [TASK])
        self.client.push_tasks.assert_called_once()

    def test_newer_global_version_does_not_mask_old_target_task(self):
        self.client.push_tasks = mock.Mock(return_value=[ACK])
        self.client.get_current_version = mock.Mock(return_value=10)
        self.client.get_tasks = mock.Mock(return_value=[dict(TASK, version=7)])
        verify = mock.Mock(return_value=True)
        self.assertFalse(self.service.mutate(TASK, verify).verified)
        self.assertFalse(self.path.exists())
        verify.assert_not_called()

    def test_uncertain_delete_cannot_use_snapshot_older_than_source(self):
        self.client.push_tasks = mock.Mock(side_effect=AmbiguousWriteError("lost"))
        self.client.get_current_version = mock.Mock(return_value=5)
        self.client.get_tasks = mock.Mock(return_value=[])
        verify = mock.Mock(return_value=True)
        with self.assertRaises(WriteOutcomeUnknownError):
            self.service.mutate(dict(TASK, version=6, delete=True), verify)
        verify.assert_not_called()

    def test_version_regression_keeps_original_floor(self):
        self.client.get_current_version = mock.Mock(return_value=7)
        self.client.get_tasks = mock.Mock(return_value=[])
        with self.assertRaises(SnapshotConsistencyError):
            self.service.snapshot_full(expected_version=8)
        self.assertFalse(self.path.exists())

    def test_dry_run_full_never_touches_cache_and_fetch_never_persists(self):
        self.client.get_current_version = mock.Mock(return_value=7)
        self.client.get_tasks = mock.Mock(return_value=[TASK])
        with mock.patch.object(self.service, "cache") as cache:
            self.assertEqual(self.service.snapshot_full(persist=False), [TASK])
            self.assertEqual(cache.mock_calls, [])
        self.assertEqual(self.service.snapshot_fetch(persist=False), [TASK])
        self.assertFalse(self.path.exists())
        self.cache.save(7, [])
        os.chmod(self.path, 0o644)
        self.assertEqual(self.service.snapshot_fetch(persist=False), [])
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o644)

    def test_corrupt_caches_are_misses(self):
        for content in (b"\xff", b"{", b"[" * 2000, b"9" * 5000, b"null"):
            self.path.write_bytes(content)
            self.cache.categories_path.write_bytes(content)
            self.assertIsNone(self.cache.load(1))
            self.assertIsNone(self.cache.load_categories())
        self.cache.save(1, [TASK])
        data = json.loads(self.path.read_text())
        for patch in (
            {"user_id": True},
            {"server_version": True},
            {"schema_version": 2.0},
            *({"tasks": tasks} for tasks in INVALID_TASKS),
        ):
            self.path.write_text(json.dumps({**data, **patch}))
            self.assertIsNone(self.cache.load(1))

    def test_categories_ttl_refresh_and_empty_list(self):
        self.client.get_categories = mock.Mock(side_effect=[[CATEGORY], [], [CATEGORY], []])
        with mock.patch("time.time", return_value=1000) as clock:
            self.assertEqual(self.service.categories(), {5: CATEGORY})
            other = TodoService(self.creds, self.client, self.cache)
            clock.return_value += CATEGORY_CACHE_TTL - 1
            self.assertEqual(other.categories(), {5: CATEGORY})
            self.client.get_categories.assert_called_once()
            clock.return_value += 1
            self.assertEqual(other.categories(), {})
            self.assertEqual(other.categories(), {})
            self.assertEqual(other.categories(refresh=True), {5: CATEGORY})
            clock.return_value -= 1
            self.assertEqual(other.categories(), {})
            self.assertEqual(self.client.get_categories.call_count, 4)

    def test_category_privacy_and_isolation(self):
        self.cache.save_categories([CATEGORY])
        path = self.cache.categories_path
        self.assertNotIn(self.creds.token, path.read_text())
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        for creds, base in (
            (Credentials(self.creds.token, 2), self.client.api_base),
            (Credentials("rotated", 1), self.client.api_base),
            (self.creds, "https://other.test"),
        ):
            self.assertIsNone(SnapshotCache(creds, base, self.path).load_categories())
        self.cache.save(1, [TASK])
        self.cache.invalidate()
        self.assertEqual(self.cache.load_categories(), [CATEGORY])

    def test_dry_run_categories_never_persist(self):
        self.client.get_categories = mock.Mock(return_value=[CATEGORY])
        self.assertEqual(self.service.categories(persist=False), {5: CATEGORY})
        self.assertFalse(self.cache.categories_path.exists())
        self.cache.save_categories([])
        self.assertEqual(self.service.categories(persist=False), {})
        self.assertEqual(self.service.categories(refresh=True, persist=False), {5: CATEGORY})
        self.assertEqual(self.cache.load_categories(), [])

    def test_category_cache_failure_preserves_previous_file_and_result(self):
        self.cache.save_categories([])
        self.client.get_categories = mock.Mock(return_value=[CATEGORY])
        with (
            mock.patch.object(self.cache, "load_categories", side_effect=OSError("read")),
            mock.patch("todo_cli.cache.os.replace", side_effect=OSError("write")),
        ):
            self.assertEqual(self.service.categories(), {5: CATEGORY})
        self.assertIn("缓存写入失败", self.service.last_cache_warning)
        self.assertEqual(self.cache.load_categories(), [])
        self.assertEqual(list(self.path.parent.glob("*.tmp")), [])

    def test_bad_category_data_is_not_cached_or_returned(self):
        self.client.get_categories = mock.Mock(return_value=[CATEGORY])
        for malformed in ([{}], [dict(CATEGORY, categoryId=True)], [CATEGORY, CATEGORY]):
            self.cache.save_categories(malformed)
            self.assertEqual(self.service.categories(), {5: CATEGORY})
            with mock.patch.object(self.client, "get_categories", return_value=malformed):
                with self.assertRaises(ProtocolError):
                    self.service.categories(refresh=True)
            self.assertEqual(self.cache.load_categories(), [CATEGORY])
