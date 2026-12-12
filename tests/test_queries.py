"""Offline contracts for read commands; no credentials, cache or transport."""

from __future__ import annotations

import argparse
import io
import json
import os
import unittest
from contextlib import redirect_stderr
from datetime import datetime
from unittest import mock
from zoneinfo import ZoneInfo

from todo_cli import cli, dates, domain, queries
from todo_cli.client import TransportError

ZONE = ZoneInfo("America/Los_Angeles")
NOW = datetime(2026, 3, 8, 12, tzinfo=ZONE)  # Sunday, daylight saving starts.


def stamp(iso):
    return int(datetime.fromisoformat(iso).replace(tzinfo=ZONE).timestamp() * 1000)


def task(key, due=None, **fields):
    return {"taskId": key, "taskContent": key, "todoTime": stamp(due) if due else 0, **fields}


class QueryTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(mock.patch.dict(os.environ, {"TODO_CLI_TZ": ZONE.key}))
        clock = self.enterContext(mock.patch.object(cli, "datetime", wraps=datetime))
        clock.now.return_value = NOW
        self.enterContext(mock.patch.object(dates, "datetime", clock))
        self.tasks = []
        self.service = mock.Mock(spec_set=["snapshot_fetch", "snapshot_full"])
        self.service.snapshot_fetch.return_value = self.tasks
        self.service.snapshot_full.return_value = self.tasks
        self.enterContext(mock.patch.object(cli, "get_service", return_value=self.service))
        self.categories = self.enterContext(
            mock.patch.object(
                cli,
                "_categories",
                return_value={
                    2: {"categoryId": 2, "categoryName": "学习", "listSort": 20},
                    4: {"categoryId": 4, "categoryName": "旅行", "listSort": 10},
                },
            )
        )
        self.emit = self.enterContext(mock.patch.object(cli, "emit", create=True))
        self.parser = argparse.ArgumentParser()
        self.parser.add_argument("--json", action="store_true")
        queries.add_read_commands(self.parser.add_subparsers(dest="cmd", required=True))

    def query(self, *argv, text=False):
        self.emit.reset_mock()
        args = self.parser.parse_args(list(argv) if text else ["--json", *argv])
        self.assertIs(args.func, queries.run)
        args.func(args)
        self.emit.assert_called_once()
        actual, data, output = self.emit.call_args.args
        self.assertIs(actual, args)
        self.assertIsInstance(output, str)
        json.dumps(data)
        if "tasks" in data:
            self.assertEqual(data["returned"], len(data["tasks"]))
            self.assertLessEqual(data["returned"], data["total"])
        return output if text else data

    def ids(self, *argv):
        return [t["taskId"] for t in self.query(*argv)["tasks"]]

    def test_defaults_limits_and_sort_do_not_mutate_snapshot(self):
        self.tasks.extend(
            [
                task("a", "2026-03-09", createTime=1),
                task("b", createTime=3),
                task("c", "2026-03-08", createTime=2, complete=True),
                task("gone", delete=True),
            ]
        )
        self.assertEqual(self.ids("list"), ["b", "a"])
        self.assertEqual(self.ids("list", "--all", "--sort", "due", "--limit", "0"), ["c", "a", "b"])
        result = self.query("list", "--limit", "1")
        self.assertEqual((result["total"], result["returned"]), (2, 1))
        self.assertIn("共 2 条，显示 1 条", self.query("list", "--limit", "1", text=True))
        self.assertEqual([t["taskId"] for t in self.tasks], ["a", "b", "c", "gone"])
        self.categories.assert_not_called()

    def test_filters_intersect_and_use_inclusive_calendar_dates(self):
        fields = {"standbyInt1": 2, "snowAssess": 0, "reminderTime": 1, "complete": True}
        self.tasks.append(task("ok", "2026-03-08 23:59:59.999", **fields))
        for key, bad in [
            ("standbyInt1", 4),
            ("snowAssess", 2),
            ("reminderTime", 0),
            ("complete", False),
        ]:
            self.tasks.append(task(key, "2026-03-08", **{**fields, key: bad}))
        self.tasks.extend(
            [
                task("early", "2026-03-07", **fields),
                task("late", "2026-03-09", **fields),
                task("none", **fields),
            ]
        )
        flags = [
            "--from",
            "2026-03-08",
            "--to",
            "today",
            "--difficulty",
            "0",
            "--completed",
            "--has-reminder",
        ]
        self.assertEqual(self.ids("list", *flags, "--cat", "2"), ["ok"])
        self.categories.assert_not_called()
        self.assertEqual(self.ids("list", *flags, "--cat", "学习"), ["ok"])
        self.categories.assert_called_once()
        self.assertNotIn("none", self.ids("list", "--all", "--to", "2026-03-08"))

    def test_search_subtask_titles_not_markup(self):
        self.tasks.extend(
            [
                task("a", standbyStr2="- [x]Go Trip[end] -- [ ]go trip", updateTime=3, complete=True),
                task("b", taskDescribe="GO TRIP", updateTime=1),
                task("go trip", updateTime=2),
                task("deleted", taskDescribe="go trip", delete=True),
            ]
        )
        self.assertEqual(self.ids("search", "Go trip"), ["a", "go trip", "b"])
        self.assertEqual(self.ids("search", "end"), [])
        self.assertEqual(self.ids("search", "trip", "--pending"), ["go trip", "b"])
        output = self.query("search", "trip", "--limit", "1", "--subtasks", text=True)
        self.assertIn("命中 3 条", output)
        self.assertIn("- [x] Go Trip", output)

    def test_today_summary_is_not_truncated_and_excludes_past_completions(self):
        self.tasks.extend(
            [
                task("done", "2026-03-08", complete=True),
                task("pending", "2026-03-08"),
                task("late", "2026-03-07"),
                task("past", "2026-03-07", complete=True),
                task("future", "2026-03-09"),
                task("none", todoTime=None),
            ]
        )
        result = self.query("today", "--limit", "1")
        self.assertEqual(
            (result["total"], result["overdue"], result["pending"], result["completed"]), (3, 1, 1, 1)
        )
        self.assertEqual(self.ids("today", "--strict"), ["pending", "done"])
        self.assertEqual(self.ids("today", "--completed"), ["done"])
        self.assertEqual(self.ids("today", "--pending"), ["late", "pending"])
        self.assertIn("今天 1 待办 / 1 完成；拖延 1 条", self.query("today", text=True))

    def test_periods_cross_dst_and_week_boundary(self):
        self.tasks.extend(
            task(day, f"2026-{day}")
            for day in ("02-28", "03-01", "03-02", "03-08", "03-09", "03-10", "03-15", "03-16", "04-01")
        )
        self.assertEqual(self.ids("tomorrow"), ["03-09"])
        self.assertEqual(self.ids("week"), ["03-02", "03-08"])
        self.assertEqual(self.ids("week", "--next"), ["03-09", "03-10", "03-15"])
        self.assertEqual(
            self.ids("month"), ["03-01", "03-02", "03-08", "03-09", "03-10", "03-15", "03-16"]
        )
        self.assertEqual(self.ids("agenda"), ["03-08", "03-09", "03-10"])
        self.assertEqual(self.ids("agenda", "--days", "2"), ["03-08", "03-09"])
        self.assertEqual(self.ids("list", "--week", "--from", "2026-03-08"), ["03-08"])
        self.assertEqual(self.ids("search", "03", "--week", "--to", "2026-03-03"), ["03-02"])

    def test_inbox_no_date_and_lazy_category_rendering(self):
        self.tasks.extend(
            [
                task("work", standbyInt1=2, createTime=1),
                task("free", createTime=2),
                task("done", complete=True),
                task("dated", "2026-03-08"),
            ]
        )
        self.assertEqual(self.ids("inbox"), ["free"])
        self.assertEqual(self.ids("list", "--no-date"), ["free", "work"])
        self.assertEqual(self.ids("list", "--no-date", "--cat", "0"), ["free"])
        self.query("list", "--limit", "1", text=True)
        self.categories.assert_not_called()
        self.assertIn("[学习]", self.query("list", "--refresh", text=True))
        self.categories.assert_called_once_with(self.service, refresh=True)
        self.service.snapshot_full.assert_called_once_with()

    def test_overdue_preserves_age_and_counts(self):
        self.tasks.extend(
            [
                task("a", "2026-03-07"),
                task("b", "2026-03-06"),
                task("c", "2026-03-04", complete=True),
                task("d"),
            ]
        )
        self.assertEqual(self.ids("overdue"), ["b", "a"])
        output = self.query("overdue", "--limit", "1", "--no-id", text=True)
        self.assertIn("b  ⏳ 2 天", output)
        self.assertIn("拖延 2 条", output)

    def test_category_outage_only_degrades_optional_display(self):
        self.tasks.append(task("sample", standbyInt1=2, createTime=stamp("2026-01-01")))
        self.categories.side_effect = TransportError("private details")
        for command in ("list", "review"):
            with self.subTest(command=command):
                output = self.query(command, text=True)
                self.assertIn("sample", output)
                self.assertNotIn("[学习]", output)
                data = self.emit.call_args.args[1]
                self.assertEqual(data["tasks"], self.tasks)
                self.assertEqual(len(data["warnings"]), 1)
                self.assertIn("分类读取失败", data["warnings"][0])
                self.assertNotIn("private details", str(data))
        for argv in (("cats",), ("list", "--cat", "学习"), ("list", "--cat", "2")):
            with self.subTest(argv=argv), self.assertRaises(TransportError):
                self.query(*argv, text=True)
            self.emit.assert_not_called()

    def test_missing_categories_refresh_once_for_all_visible_rows(self):
        self.tasks.extend(
            [
                task("late", "2026-03-07", standbyInt1=2),
                task("now", "2026-03-08", standbyInt1=4),
                task("other", "2026-03-08", standbyInt1=4),
            ]
        )
        self.categories.side_effect = [{}, self.categories.return_value]
        output = self.query("today", text=True)
        self.assertIn("[学习]", output)
        self.assertEqual(output.count("[旅行]"), 2)
        self.assertFalse(self.emit.call_args.args[1].get("warnings"))
        self.assertEqual(
            self.categories.call_args_list,
            [
                mock.call(self.service, refresh=False),
                mock.call(self.service, refresh=True),
            ],
        )

    def test_refresh_does_not_loop_when_ids_remain_unknown(self):
        self.tasks.extend([task("known", standbyInt1=2), task("unknown", standbyInt1=99)])
        for flags, calls in (((), 2), (("--refresh",), 1)):
            with self.subTest(flags=flags):
                self.categories.reset_mock()
                output = self.query("list", *flags, text=True)
                self.assertIn("[学习]", output)
                self.assertIn("unknown", output)
                self.assertEqual(len(self.emit.call_args.args[1]["warnings"]), 1)
                self.assertEqual(self.categories.call_count, calls)
                self.assertEqual(
                    self.categories.call_args_list.count(mock.call(self.service, refresh=True)), 1
                )

    def test_failed_category_refresh_keeps_tasks(self):
        self.tasks.append(task("new", standbyInt1=99))
        self.categories.side_effect = [{}, TransportError("offline")]
        self.assertIn("new", self.query("list", text=True))
        self.assertEqual(self.categories.call_count, 2)
        self.assertIn("分类读取失败", self.emit.call_args.args[1]["warnings"][0])

    def test_json_never_resolves_labels_for_display(self):
        self.tasks.append(task("new", "2026-03-08", standbyInt1=99, createTime=stamp("2026-01-01")))
        self.categories.side_effect = TransportError("offline")
        for argv in (
            ("list",),
            ("today", "--refresh"),
            ("list", "--cat", "99"),
            ("search", "new"),
            ("review",),
        ):
            with self.subTest(argv=argv):
                data = self.query(*argv)
                self.assertEqual(data["tasks"], self.tasks)
                self.assertFalse(data.get("warnings"))
        self.categories.assert_not_called()
        for argv in (("cats",), ("list", "--cat", "学习")):
            with self.subTest(argv=argv), self.assertRaises(TransportError):
                self.query(*argv)

    def test_overdue_uses_cli_clock_across_short_day(self):
        cli.datetime.now.return_value = datetime(2026, 3, 9, 12, tzinfo=ZONE)
        self.tasks.append(task("过期待办", "2026-03-08", reminderTime=1))
        self.assertIn("过期待办  ⏳ 1 天", self.query("overdue", text=True))

    def test_show_and_categories(self):
        self.tasks.append(task("key", taskDescribe="例子"))
        self.assertEqual(self.query("show", "key"), {"task": self.tasks[0]})
        self.assertEqual(json.loads(self.query("show", "key", text=True)), self.tasks[0])
        self.categories.assert_not_called()
        self.service.reset_mock()
        result = self.query("cats", "--refresh")
        self.assertEqual([c["categoryId"] for c in result["categories"]], [4, 2])
        self.categories.assert_called_once_with(self.service, refresh=True)
        self.assertEqual(self.service.mock_calls, [])

    def test_review_counts_same_cohort_for_rate(self):
        recent, earlier = stamp("2026-03-03"), stamp("2026-03-01")
        self.tasks.extend(
            [
                task("old", createTime=earlier, syncTime=recent, complete=True),
                task("older", createTime=earlier, syncTime=recent, complete=True),
                task("new", createTime=recent, syncTime=recent, complete=True),
                task("open", "2026-03-06", createTime=recent),
                task("deleted", delete=True, createTime=recent),
                task("stale", createTime=stamp("2026-01-01"), standbyInt1=2),
                task("backlog", createTime=stamp("2026-01-02")),
                task("missing"),
            ]
        )
        result = self.query("review", "--week", "--long-limit", "1")
        self.service.snapshot_fetch.assert_called_once_with()
        self.service.snapshot_full.assert_not_called()
        self.assertEqual((result["added"], result["completed"], result["added_completed"]), (2, 3, 1))
        self.assertEqual(result["completion_rate"], 50)
        self.assertEqual((result["overdue"], result["inbox"]), (1, 2))
        self.assertEqual((result["total"], result["returned"]), (2, 1))
        self.assertEqual(result["tasks"][0]["taskId"], "stale")
        self.assertEqual(self.query("review", "--month", "--refresh")["completion_rate"], 75)
        self.service.snapshot_full.assert_called_once_with()
        self.query("review", "--long-limit", "0", text=True)
        self.categories.assert_not_called()
        self.assertIn("[学习]", self.query("review", text=True))
        self.categories.assert_called_once()

    def test_invalid_ranges_and_limits_do_not_fetch(self):
        for argv in (
            ["agenda", "--days", "0"],
            ["list", "--limit", "-1"],
            ["search", "a", "--completed", "--pending"],
            ["review", "--week", "--month"],
        ):
            with self.subTest(argv=argv), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                self.query(*argv)
        for argv in (
            ["list", "--from", "tomorrow", "--to", "today"],
            ["list", "--to", "today", "--no-date"],
        ):
            with self.subTest(argv=argv), self.assertRaises(domain.InputError):
                self.query(*argv)
        self.assertEqual(self.service.mock_calls, [])
