"""授权观测离线测试：仅使用虚构凭证和内存存储。"""

import json
import re
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from todo_cli.auth_events import AuthEvents
from todo_cli.credentials import Credentials
from todo_cli.errors import DomainError


class MemoryStore:
    def __init__(self):
        self.data = {}
        self.mutex = threading.Lock()
        self.locked = None
        self.writes = 0

    @contextmanager
    def lock(self, key):
        with self.mutex:
            self.locked = key
            try:
                yield
            finally:
                self.locked = None

    def read(self, key):
        assert re.fullmatch("[A-Za-z0-9_-]+", key)
        return self.data.get(key)

    def write(self, key, data):
        assert self.locked == key
        self.data[key] = data
        self.writes += 1


class AuthEventsTest(unittest.TestCase):
    def setUp(self):
        self.store = MemoryStore()
        self.credentials = Credentials("mock-token-one", 958372641, "mock-name", "mock-source")
        self.base = "https://mock-api.invalid"
        self.tracker = AuthEvents(self.credentials, self.base, self.store)

    def test_no_observation_on_read(self):
        stats = self.tracker.status()
        for key in ("first_seen", "last_seen", "last_result", "last_success", "last_failure"):
            self.assertIsNone(stats[key])
            self.assertIsNone(stats["current_credential"][key])
        self.assertFalse(stats["auth_invalid"])
        self.assertEqual(stats["credential_changes"], 0)
        self.assertEqual(self.tracker.events(), [])
        self.assertEqual(self.store.data, {})

    def test_only_explicit_results_transition_and_reads_never_consume(self):
        for result in ("network", "protocol", "ok"):
            self.assertIsNone(self.tracker.observe(result))
            self.assertFalse(self.tracker.status()["auth_invalid"])
        revoked = self.tracker.observe("auth", pending_count=0)
        self.assertEqual(revoked["event"], "auth_revoked")
        self.assertEqual(revoked["pending_count"], 0)
        for result in ("auth", "network", "protocol", "auth"):
            self.assertIsNone(self.tracker.observe(result, pending_count=9))
            self.assertTrue(self.tracker.status()["auth_invalid"])
        recovered = self.tracker.observe("ok")
        self.assertEqual(recovered["event"], "auth_recovered")
        self.assertIsNone(recovered["pending_count"])
        self.assertFalse(self.tracker.status()["auth_invalid"])
        self.assertIsNone(self.tracker.observe("ok"))
        self.assertEqual(self.tracker.events(), [recovered, revoked])
        self.assertEqual(self.tracker.events(1), [recovered])
        self.assertEqual(self.tracker.events(0), [])
        self.assertEqual(self.tracker.observe("auth")["event"], "auth_revoked")

    @patch(
        "todo_cli.auth_events.time.time_ns",
        side_effect=[t * 1_000_000 for t in (10, 12, 19, 20, 23, 21)],
    )
    def test_switch_preserves_account_alert_and_resets_credential_stats(self, clock):
        self.tracker.observe("ok")
        revoked = self.tracker.observe("auth")
        other = AuthEvents(
            Credentials("mock-token-two", self.credentials.user_id), self.base, self.store
        )
        status = other.status()
        self.assertEqual(status["first_seen"], 10)
        self.assertEqual(status["credential_changes"], 0)
        self.assertTrue(status["auth_invalid"])
        self.assertIsNone(status["current_credential"]["first_seen"])
        self.assertEqual(self.store.writes, 2)
        self.assertIsNone(other.observe("network"))
        self.assertTrue(other.status()["auth_invalid"])
        self.assertFalse(other.status()["current_credential"]["auth_invalid"])
        self.assertIsNone(other.observe("protocol"))
        recovered = other.observe("ok", pending_count=3)
        self.assertEqual(recovered["event"], "auth_recovered")
        self.assertEqual(recovered["pending_count"], 3)
        self.assertIsNone(other.observe("ok"))  # 时钟回拨
        self.assertEqual(self.tracker.events(), [recovered, revoked])
        status = other.status()
        self.assertEqual(status["credential_changes"], 1)
        self.assertEqual(status["longest_gap"], 7)
        self.assertEqual(status["longest_success_gap"], 13)
        current = status["current_credential"]
        self.assertEqual(current["first_seen"], 19)
        self.assertEqual(current["longest_gap"], 3)
        self.assertEqual(current["longest_success_gap"], 0)
        for stats in (status, current):
            self.assertEqual(stats["last_failure"], 20)
            self.assertEqual(stats["last_failure_kind"], "protocol")
            self.assertEqual(stats["last_success"], 23)
            self.assertEqual(stats["last_seen"], 23)
            self.assertFalse(stats["auth_invalid"])
        self.assertIsNone(self.tracker.status()["current_credential"]["last_success"])

    def test_direct_recovery_with_replacement_token(self):
        self.tracker.observe("auth")
        other = AuthEvents(Credentials("replacement", self.credentials.user_id), self.base, self.store)
        self.assertEqual(other.observe("ok")["event"], "auth_recovered")
        self.assertIsNone(other.status()["current_credential"]["last_failure"])
        self.assertIsNone(other.observe("ok"))
        self.assertEqual(other.status()["credential_changes"], 1)

    def test_isolation_and_redaction(self):
        item = self.tracker.observe("auth", pending_count=2)
        same = AuthEvents(self.credentials, self.base + "/", self.store)
        self.assertIsNone(same.observe("auth"))
        self.assertEqual(same.events(), [item])
        for other in (
            AuthEvents(Credentials(self.credentials.token, 4321), self.base, self.store),
            AuthEvents(self.credentials, self.base + "/alt", self.store),
        ):
            self.assertEqual(other.events(), [])
            self.assertFalse(other.status()["auth_invalid"])
            self.assertIsNone(other.observe("ok"))
        self.assertTrue(same.status()["auth_invalid"])
        self.assertEqual(set(item), {"event", "time", "id", "pending_count"})
        self.assertNotIn(self.credentials.token_fingerprint, json.dumps(item))
        saved = json.dumps([self.store.data, self.tracker.status()])
        for text in (
            self.credentials.token,
            str(self.credentials.user_id),
            self.credentials.user_name,
            self.credentials.source,
            self.base,
        ):
            self.assertNotIn(text, saved)
        item.clear()
        same.events()[0].clear()
        same.status()["current_credential"].clear()
        self.assertEqual(same.events()[0]["event"], "auth_revoked")

    def test_bounded_unique_history_in_write_order(self):
        with patch("todo_cli.auth_events.time.time_ns", return_value=1_000_000):
            items = [self.tracker.observe("ok" if i % 2 else "auth") for i in range(110)]
        self.assertEqual(len({item["id"] for item in items}), 110)
        self.assertEqual(self.tracker.events(), items[::-1][:20])
        self.assertEqual(self.tracker.events(500), items[::-1][:100])
        self.assertEqual(len(next(iter(self.store.data.values()))["events"]), 100)

    def test_concurrent_observers_emit_once_per_transition(self):
        with ThreadPoolExecutor(max_workers=6) as pool:
            for result in ("auth", "ok"):
                results = list(pool.map(self.tracker.observe, [result] * 30))
                self.assertEqual(sum(item is not None for item in results), 1)
        self.assertEqual(len(self.tracker.events()), 2)
        self.assertEqual(self.store.writes, 60)

    def test_invalid_input_never_written(self):
        for bad in ("task text", "", None, [], "AUTH"):
            with self.assertRaises(ValueError):
                self.tracker.observe(bad)
        for bad in (-1, True, 1.5, "task text"):
            with self.assertRaises(ValueError):
                self.tracker.observe("auth", pending_count=bad)
            with self.assertRaises(ValueError):
                self.tracker.events(bad)
        self.assertEqual(self.store.data, {})

    def test_corruption_never_returned_or_overwritten(self):
        self.tracker.observe("auth")
        key, state = next(iter(self.store.data.items()))
        item = state["events"][0]
        for bad in (
            {},
            [],
            {**state, "scope": "wrong"},
            {**state, "schema": True},
            {**state, "credential_changes": -1},
            {**state, "fingerprint": "raw token"},
            {**state, "account": {**state["account"], "last_seen": "unexpected"}},
            {**state, "current_credential": {**state["current_credential"], "auth_invalid": 1}},
            {**state, "events": []},
            {**state, "events": [item, item]},
            *(
                {**state, "events": [{**item, field: "task text"}]}
                for field in ("id", "time", "event", "pending_count", "extra")
            ),
        ):
            self.store.data[key] = deepcopy(bad)
            for call in (self.tracker.status, self.tracker.events, lambda: self.tracker.observe("ok")):
                with self.assertRaises(DomainError):
                    call()
                self.assertEqual(self.store.data[key], bad)
        self.assertEqual(self.store.writes, 1)

    def test_private_store_restart_and_corrupt_file(self):
        with TemporaryDirectory() as tmp, patch.object(Path, "home", return_value=Path(tmp)):
            first = AuthEvents(self.credentials, self.base)
            self.assertEqual(first.events(), [])
            self.assertFalse(list(Path(tmp).iterdir()))
            notification = first.observe("auth")
            second = AuthEvents(self.credentials, self.base)
            self.assertIsNone(second.observe("auth"))
            self.assertEqual(second.events(), [notification])
            (path,) = Path(tmp).rglob("auth_*.json")
            path.write_bytes(b"{")
            for call in (second.status, second.events, lambda: second.observe("ok")):
                with self.assertRaises(DomainError):
                    call()
            self.assertEqual(path.read_bytes(), b"{")

    def test_store_errors_propagate_without_reset_or_false_notification(self):
        self.tracker.observe("auth")
        for method in ("read", "write"):
            with patch.object(self.store, method, side_effect=OSError("store unavailable")):
                with self.assertRaises(OSError):
                    self.tracker.observe("ok")
            self.assertTrue(self.tracker.status()["auth_invalid"])
            self.assertEqual(len(self.tracker.events()), 1)
