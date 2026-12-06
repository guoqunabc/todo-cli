"""快照一致性和统一写后核验服务测试。"""

from __future__ import annotations

import unittest
from unittest import mock

from todo_cli.client import AmbiguousWriteError, ApiError
from todo_cli.credentials import Credentials
from todo_cli.domain import (
    SnapshotConsistencyError,
    TodoService,
    WriteOutcomeUnknownError,
    WriteVerificationError,
)


class FakeCache:
    def __init__(self):
        self.saved = []
        self.invalidated = False

    def load(self, _version):
        return None

    def save(self, version, tasks):
        self.saved.append((version, tasks))

    def invalidate(self):
        self.invalidated = True


class VersionRaceClient:
    api_base = "https://example.test"

    def __init__(self, versions, task_snapshots):
        self.versions = iter(versions)
        self.task_snapshots = iter(task_snapshots)

    def get_current_version(self):
        return next(self.versions)

    def get_tasks(self):
        return next(self.task_snapshots)


class TodoServiceTest(unittest.TestCase):
    def setUp(self):
        self.credentials = Credentials("token", 7, source="test")

    def test_snapshot_retries_if_version_changes_mid_fetch(self):
        old_tasks = [{"taskId": "old"}]
        current_tasks = [{"taskId": "current"}]
        client = VersionRaceClient([10, 11, 11], [old_tasks, current_tasks])
        cache = FakeCache()
        service = TodoService(self.credentials, client=client, cache=cache)

        result = service.snapshot_full()

        self.assertEqual(result, current_tasks)
        self.assertEqual(cache.saved, [(11, current_tasks)])

    def test_snapshot_never_saves_continuously_changing_data(self):
        client = VersionRaceClient(
            [1, 2, 3, 4],
            [[{"taskId": "a"}], [{"taskId": "b"}], [{"taskId": "c"}]],
        )
        cache = FakeCache()
        service = TodoService(self.credentials, client=client, cache=cache)

        with self.assertRaises(SnapshotConsistencyError):
            service.snapshot_full(max_attempts=3)

        self.assertEqual(cache.saved, [])

    def test_cache_write_failure_does_not_discard_valid_snapshot(self):
        client = VersionRaceClient([5, 5], [[{"taskId": "current"}]])
        cache = FakeCache()
        cache.save = mock.Mock(side_effect=OSError("read only"))
        service = TodoService(self.credentials, client=client, cache=cache)

        result = service.snapshot_full()

        self.assertEqual(result, [{"taskId": "current"}])
        self.assertIn("缓存写入失败", service.last_cache_warning)

    def test_ack_success_but_refresh_failure_returns_committed_warning(self):
        client = mock.Mock(api_base="https://example.test")
        client.push_tasks.return_value = [{"taskId": "t1", "version": 8, "succeed": True}]
        cache = FakeCache()
        service = TodoService(self.credentials, client=client, cache=cache)
        service.snapshot_full = mock.Mock(side_effect=ApiError("offline"))

        outcome = service.mutate({"taskId": "t1"}, lambda _tasks: True)

        self.assertEqual(outcome.version, 8)
        self.assertFalse(outcome.verified)
        self.assertIn("云端已提交", outcome.warning)
        self.assertTrue(cache.invalidated)
        client.push_tasks.assert_called_once()

    def test_ack_success_but_wrong_remote_state_fails_verification(self):
        client = mock.Mock(api_base="https://example.test")
        client.push_tasks.return_value = [{"taskId": "t1", "version": 8, "succeed": True}]
        service = TodoService(self.credentials, client=client, cache=FakeCache())
        service.snapshot_full = mock.Mock(return_value=[{"taskId": "t1", "complete": False}])

        with self.assertRaises(WriteVerificationError):
            service.mutate(
                {"taskId": "t1"},
                lambda tasks: tasks[0].get("complete") is True,
            )

    def test_lost_response_is_recovered_by_remote_state(self):
        client = mock.Mock(api_base="https://example.test")
        client.push_tasks.side_effect = AmbiguousWriteError("lost")
        service = TodoService(self.credentials, client=client, cache=FakeCache())
        service.snapshot_full = mock.Mock(return_value=[{"taskId": "t1", "complete": True, "version": 9}])

        outcome = service.mutate(
            {"taskId": "t1"},
            lambda tasks: tasks[0].get("complete") is True,
        )

        self.assertTrue(outcome.verified)
        self.assertTrue(outcome.recovered_from_ambiguous)
        self.assertEqual(outcome.version, 9)
        client.push_tasks.assert_called_once()

    def test_lost_response_is_not_blindly_replayed(self):
        client = mock.Mock(api_base="https://example.test")
        client.push_tasks.side_effect = AmbiguousWriteError("lost")
        service = TodoService(self.credentials, client=client, cache=FakeCache())
        service.snapshot_full = mock.Mock(return_value=[])

        with self.assertRaises(WriteOutcomeUnknownError):
            service.mutate({"taskId": "t1"}, lambda _tasks: False)

        client.push_tasks.assert_called_once()

    def test_malformed_ack_is_reconciled_by_remote_state(self):
        client = mock.Mock(api_base="https://example.test")
        client.push_tasks.return_value = [{"taskId": "wrong", "succeed": True}]
        service = TodoService(self.credentials, client=client, cache=FakeCache())
        service.snapshot_full = mock.Mock(
            return_value=[{"taskId": "t1", "complete": True, "version": 12}],
        )

        outcome = service.mutate(
            {"taskId": "t1"},
            lambda tasks: tasks[0].get("complete") is True,
        )

        self.assertTrue(outcome.recovered_from_ambiguous)
        self.assertEqual(outcome.version, 12)
        client.push_tasks.assert_called_once()


if __name__ == "__main__":
    unittest.main(verbosity=2)
