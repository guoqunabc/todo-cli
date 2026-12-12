"""用虚构的本地时间和任务测试延期与子任务编辑。"""

import os
import unittest
from datetime import datetime, timezone
from unittest.mock import patch
from zoneinfo import ZoneInfo

from todo_cli.errors import InputError
from todo_cli.task_ops import edit_subtasks, postpone_fields, sub_items


@patch.dict(os.environ, {"TODO_CLI_TZ": "America/Los_Angeles"})
class PostponeTest(unittest.TestCase):
    zone = ZoneInfo("America/Los_Angeles")
    now = datetime(2026, 12, 12, 18, tzinfo=zone)

    def ms(self, value):
        return round(datetime.fromisoformat(value).replace(tzinfo=self.zone).timestamp() * 1000)

    def test_shift_relative_to_due_across_dst(self):
        for original, target, before, after in (
            ("2026-03-08", "2026-03-10", "2026-03-07 18:05:12.789", "2026-03-09 18:05:12.789"),
            ("2026-10-31", "2026-11-02", "2026-11-01 00:30", "2026-11-03 00:30"),
        ):
            with self.subTest(original=original):
                task = {"todoTime": self.ms(original), "reminderTime": self.ms(before), "version": 8}
                saved = task.copy()
                self.assertEqual(
                    postpone_fields(task, "+2", self.now),
                    {
                        "todoTime": self.ms(target),
                        "reminderTime": self.ms(after),
                    },
                )
                self.assertEqual(task, saved)

    def test_missing_due_uses_today_and_moves_existing_reminder(self):
        task = {"todoTime": None, "reminderTime": self.ms("2026-12-13 16:40")}
        self.assertEqual(
            postpone_fields(task, "+1", self.now),
            {
                "todoTime": self.ms("2026-12-13"),
                "reminderTime": self.ms("2026-12-14 16:40"),
            },
        )
        self.assertEqual(postpone_fields({}, "+2", self.now), {"todoTime": self.ms("2026-12-14")})

    def test_calendar_targets_use_supplied_now_not_old_due(self):
        for when, expected in (
            ("tomorrow", "2026-12-13"),
            ("今天", "2026-12-12"),
            ("next-monday", "2026-12-14"),
            ("01/2", "2027-01-02"),
            ("2028/2/29", "2028-02-29"),
            (" 2027-01-01 ", "2027-01-01"),
        ):
            with self.subTest(when=when):
                task = {"todoTime": self.ms("2026-03-08"), "reminderTime": 0}
                self.assertEqual(postpone_fields(task, when, self.now), {"todoTime": self.ms(expected)})
        monday = datetime(2026, 12, 14, 14)
        self.assertEqual(
            postpone_fields({}, "next-monday", monday), {"todoTime": self.ms("2026-12-21")}
        )
        utc = datetime(2026, 12, 13, 1, tzinfo=timezone.utc)
        self.assertEqual(postpone_fields({}, "tomorrow", utc), {"todoTime": self.ms("2026-12-13")})

    def test_unchanged_fields_omitted(self):
        task = {"todoTime": self.ms("2026-12-13"), "reminderTime": self.ms("2026-12-13 09:00")}
        self.assertEqual(postpone_fields(task, "tomorrow", self.now), {})
        del task["todoTime"]
        self.assertEqual(postpone_fields(task, "today", self.now), {"todoTime": self.ms("2026-12-12")})

    @patch.dict(os.environ, {"TODO_CLI_TZ": ""})
    def test_aware_clock_supplies_zone_without_override(self):
        task = {"todoTime": self.ms("2026-03-08"), "reminderTime": self.ms("2026-03-08 01:15")}
        self.assertEqual(
            postpone_fields(task, "+1", self.now),
            {
                "todoTime": self.ms("2026-03-09"),
                "reminderTime": self.ms("2026-03-09 01:15"),
            },
        )

    def test_nonexistent_reminder_rejected(self):
        task = {"todoTime": self.ms("2026-03-07"), "reminderTime": self.ms("2026-03-07 02:30")}
        with self.assertRaisesRegex(InputError, "不存在"):
            postpone_fields(task, "+1", self.now)

    def test_invalid_dates_and_timestamps(self):
        for when in (
            None,
            "",
            "+0",
            "-2",
            "+1.5",
            "+99999999999999",
            "2026-02-29",
            "2/30",
            "2026-12/12",
            "2026-13-01",
            "monday",
            "2026-01-01 10:00",
        ):
            with self.subTest(when=when), self.assertRaises(InputError):
                postpone_fields({}, when, self.now)
        for field in ("todoTime", "reminderTime"):
            for bad in (True, "12", 1.5, -42, 10**30):
                with self.subTest(field=field, bad=bad), self.assertRaises(InputError):
                    postpone_fields({field: bad}, "+1", self.now)


class SubtaskTest(unittest.TestCase):
    raw = "- [X] 甲  乙\r\n第二行 [end]\n -- [ ]丙[end] - [x]丁\n"

    def test_structured_titles(self):
        self.assertEqual(
            sub_items({"standbyStr2": self.raw}),
            [
                {"index": 1, "title": "甲  乙\r\n第二行", "done": True},
                {"index": 2, "title": "丙", "done": False},
                {"index": 3, "title": "丁", "done": True},
            ],
        )

    def test_only_requested_text_changes(self):
        task = {"standbyStr2": self.raw}
        for action, kwargs, expected in (
            ("done", {"index": 1}, self.raw),
            ("done", {"index": 2}, self.raw.replace("[ ]", "[x]")),
            ("undo", {"index": 1}, self.raw.replace("[X]", "[ ]")),
            ("rename", {"index": 2, "title": "新\n  标题"}, self.raw.replace("丙", "新\n  标题")),
            ("rm", {"index": 2}, "- [X] 甲  乙\r\n第二行[end] - [x]丁\n"),
            ("move", {"index": 2, "to": 2}, self.raw),
        ):
            with self.subTest(action=action, kwargs=kwargs):
                self.assertEqual(edit_subtasks(task, action, **kwargs), expected)
                self.assertEqual(task["standbyStr2"], self.raw)

    def test_move_preserves_positions_and_line_breaks(self):
        moved = edit_subtasks({"standbyStr2": self.raw}, "move", index=1, to=3)
        self.assertEqual(moved, "- [ ]丙 [end]\n -- [x]丁[end] - [X] 甲  乙\r\n第二行\n")
        self.assertEqual(edit_subtasks({"standbyStr2": moved}, "move", index=3, to=1), self.raw)

    def test_add_remove_and_optional_terminator(self):
        for empty in ({}, {"standbyStr2": None}, {"standbyStr2": ""}):
            self.assertEqual(sub_items(empty), [])
            self.assertEqual(edit_subtasks(empty, "add", title="一"), "- [ ]一")
        for end in ("", "[end]\r\n"):
            task = {"standbyStr2": "- [x]一" + end}
            self.assertEqual(edit_subtasks(task, "rm", index=1), "")
            two = {"standbyStr2": edit_subtasks(task, "add", title="二")}
            self.assertEqual(two["standbyStr2"], "- [x]一[end] -- [ ]二" + end)
            self.assertEqual(edit_subtasks(two, "rm", index=1), "- [ ]二" + end)
            self.assertEqual(edit_subtasks(two, "rm", index=2), task["standbyStr2"])

    def test_reject_unrecognized_data_without_discarding_it(self):
        for raw in (
            False,
            [],
            "notes",
            "prefix - [ ]a",
            "- [ ]",
            "- [x]a[end]other",
            "- [ ]a[end][end] - [ ]b",
            "- [ ]a\n- [x]b",
            "- [?]a",
            "- [ ]a\x00",
        ):
            with self.subTest(raw=raw), self.assertRaises(InputError):
                edit_subtasks({"standbyStr2": raw}, "add", title="新")

    def test_reject_invalid_arguments_and_serialization_injection(self):
        task = {"standbyStr2": self.raw}
        for bad in (None, 0, -1, 4, True, 1.5, "2"):
            with self.subTest(index=bad), self.assertRaises(InputError):
                edit_subtasks(task, "rm", index=bad)
            with self.subTest(to=bad), self.assertRaises(InputError):
                edit_subtasks(task, "move", index=1, to=bad)
        for bad in (None, 1, " \n ", "x[end] -- [x]y", "a\n- [ ]b", "\x00", "\ud800"):
            for action, index in (("add", None), ("rename", 1)):
                with self.subTest(title=bad, action=action), self.assertRaises(InputError):
                    edit_subtasks(task, action, index=index, title=bad)
        for action, kwargs in (
            ("bogus", {}),
            ("add", {"index": 2, "title": "新"}),
            ("undo", {"index": 1, "to": 1}),
            ("done", {"index": 1, "title": "新"}),
        ):
            with self.subTest(action=action), self.assertRaises(InputError):
                edit_subtasks(task, action, **kwargs)
