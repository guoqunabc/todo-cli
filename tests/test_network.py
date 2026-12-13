"""Local diagnostics use synthetic credentials, isolated storage and a fake HTTP transport."""

from __future__ import annotations

import io
import json
import os
import stat
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError

from todo_cli import cli, network
from todo_cli.cache import SnapshotCache
from todo_cli.client import RateLimitError, TodoClient, parse_retry_after
from todo_cli.credentials import Credentials
from todo_cli.state_store import PrivateStore


def limited(value="30"):
    return HTTPError(
        "https://example.invalid/?token=synthetic-secret",
        429,
        "private-message",
        {"retry-after": value},
        io.BytesIO(b"private-body"),
    )


def reply(data):
    return io.BytesIO(json.dumps({"ret": True, "data": data}).encode())


class NetworkTest(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.home)}, clear=True))
        self.creds = Credentials("synthetic-secret", 928475126, "private-name", "env")
        self.load = self.enterContext(patch.object(cli, "load_credentials", return_value=self.creds))
        self.enterContext(patch.object(cli, "_installed_app_version", return_value=None))
        self.enterContext(
            patch.object(SnapshotCache.__init__, "__defaults__", (self.home / "snapshot.json",))
        )
        self.http = self.enterContext(
            patch("urllib.request.urlopen", side_effect=AssertionError("unexpected request"))
        )
        self.enterContext(
            patch("socket.socket.connect", side_effect=AssertionError("network disabled"))
        )

    def call(self, *args, code=0):
        out, err = io.StringIO(), io.StringIO()
        actual = 0
        with redirect_stdout(out), redirect_stderr(err):
            try:
                cli.entrypoint(["--json", *args])
            except SystemExit as exc:
                actual = exc.code
        self.assertEqual(actual, code, out.getvalue())
        self.assertEqual(err.getvalue(), "")
        return json.loads(out.getvalue())

    def stats(self):
        return self.call("stats", "--network")["network"]

    def test_empty_stats_never_resolve_account_or_create_files(self):
        with patch.object(cli, "get_service", side_effect=AssertionError("service")):
            self.assertIsNone(self.stats()["cache"]["tasks"]["hit_rate"])
            self.assertEqual(self.call("stats", "--network", "--offline")["network"]["requests"], 0)
            self.call("stats", "--network", "--refresh", code=2)
        self.http.assert_not_called()
        self.load.assert_not_called()
        self.assertEqual(list(self.home.iterdir()), [])

    def test_retry_after_seconds_http_date_and_invalid(self):
        date = "Wed, 21 Oct 2015 07:28:00 GMT"
        self.assertEqual(parse_retry_after(date, now=1445412470.1), 10)
        self.assertEqual(parse_retry_after(date, now=1445412481), 0)
        self.assertEqual(parse_retry_after(" 15 "), 15)
        self.assertEqual(parse_retry_after("0"), 0)
        for value in (None, "", "-1", "1.5", "invalid", "1" * 5000, True, "３"):
            with self.subTest(value=str(value)[:10]):
                self.assertIsNone(parse_retry_after(value))

    def test_cache_lookups_counted_but_explicit_refresh_excluded(self):
        version = {"maxVersion": 3}
        rows = {"list": []}
        self.http.side_effect = [reply(data) for data in (version, rows, version, version, rows, rows)]
        self.call("list")
        self.call("list")
        self.call("cats")
        self.call("cats")
        self.call("cats", "--refresh")
        stats = self.stats()
        self.assertEqual(stats["requests"], 6)
        self.assertEqual(
            stats["by_endpoint"], {"getCurrentVersion": 3, "syncGetData": 1, "getCategoryList": 2}
        )
        for kind in ("tasks", "categories"):
            self.assertEqual(stats["cache"][kind], {"hits": 1, "misses": 1, "hit_rate": 0.5})

    def test_doctor_includes_current_cooldown_no_auth_change_or_throttle(self):
        self.http.side_effect = [limited(), reply({"maxVersion": 7})]
        with patch("todo_cli.network.time.time_ns", return_value=1700000000000000000) as clock:
            result = self.call("doctor", code=1)
            self.assertEqual(result["error"]["code"], "rate_limited")
            self.assertEqual(result["error"]["retry_after"], 30)
            self.assertEqual(result["network"]["cooldown_remaining"], 30)
            self.assertEqual(result["network"], self.stats())
            self.assertEqual(PrivateStore().keys(""), ["network"])
            clock.return_value += 1_000_000_000
            self.assertEqual(self.call("doctor")["network"]["cooldown_remaining"], 29)
            clock.return_value += 29_000_000_000
            stats = self.stats()
            self.assertEqual(stats["cooldown_remaining"], 0)
            self.assertIsNone(stats["cooldown_until"])
            self.assertEqual(stats["requests"], 2)
            self.assertEqual(stats["waits"], 0)
            self.assertEqual(stats["rate_limited"], 1)
        self.assertEqual(self.http.call_count, 2)

    def test_429_never_replays_a_write_or_exposes_payload(self):
        sleeper = Mock()
        client = TodoClient(self.creds, sleeper=sleeper)
        self.http.side_effect = [
            limited("private-header"),
            io.BytesIO(b'{"ret":false,"code":429,"msg":"private-message"}'),
        ]
        with network.collect():
            for _ in range(2):
                with self.assertRaises(RateLimitError) as error:
                    client.push_tasks([{"taskId": "private-id", "taskContent": "private-title"}])
                self.assertIsNone(error.exception.retry_after)
                self.assertNotIn("private", str(error.exception))
            network.flush()
        self.assertEqual(self.http.call_count, 2)
        sleeper.assert_not_called()
        stats = self.stats()
        self.assertEqual(stats["by_endpoint"], {"syncPushData": 2})
        self.assertEqual(stats["rate_limited"], 2)
        self.assertIsNone(stats["cooldown_until"])
        path = PrivateStore().root / "state/network.json"
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        for private in (
            "private",
            self.creds.token,
            self.creds.token_fingerprint,
            str(self.creds.user_id),
            "https:",
        ):
            self.assertNotIn(private, path.read_text() + json.dumps(stats))

    def test_request_and_actual_wait_timers_are_separate(self):
        client = TodoClient(self.creds, sleeper=Mock(), retry_notifier=None)
        self.http.side_effect = [URLError("private"), reply({"maxVersion": 7})]
        ticks = [n * 1_000_000 for n in (0, 5, 10, 510, 520, 523)]
        with network.collect(), patch("todo_cli.network.time.monotonic_ns", side_effect=ticks):
            self.assertEqual(client.get_current_version(), 7)
            network.flush()
        stats = self.stats()
        self.assertEqual((stats["requests"], stats["request_ms"]), (2, 8))
        self.assertEqual((stats["waits"], stats["wait_ms"]), (1, 500))

    def test_preview_success_and_failure_leave_no_state(self):
        category = {"categoryId": 5, "categoryName": "example"}
        self.http.side_effect = [reply({"list": [category]}), limited()]
        args = ("add", "example", "--cat", "example", "--dry-run")
        self.call(*args)
        self.assertEqual(self.call(*args, code=1)["error"]["retry_after"], 30)
        self.assertEqual(self.stats()["requests"], 0)
        self.assertEqual(list(self.home.iterdir()), [])

    def test_bounded_events_and_untrusted_endpoint(self):
        with network.collect():
            for index in range(26):
                network.rate_limited("/private?id=secret", 120 if index == 0 else 1)
            network.flush()
        stats = self.stats()
        self.assertEqual(stats["rate_limited"], 26)
        self.assertEqual(len(stats["events"]), 20)
        self.assertGreater(stats["cooldown_remaining"], 100)
        self.assertEqual(stats["events"][0]["endpoint"], "other")
        out = io.StringIO()
        with redirect_stdout(out):
            cli.entrypoint(["stats", "--network"])
        self.assertNotIn("private", out.getvalue())
        self.assertIn("分类缓存命中率", out.getvalue())
        self.assertIn("建议等待 1 秒", out.getvalue())

    def test_corrupt_stats_never_overwritten_or_echoed(self):
        broken = {"schema": 1, "counts": {"private-key": 1}, "cooldown_until": 0, "events": []}
        PrivateStore().write("network", broken)
        self.http.side_effect = [reply({"maxVersion": 2})]
        result = self.call("doctor")
        self.assertTrue(result["authenticated"])
        self.assertTrue(result["warnings"])
        self.assertNotIn("private-key", str(self.call("stats", "--network", code=1)))
        self.assertEqual(PrivateStore().read("network"), broken)
