"""日期与提醒回归测试。只使用固定时钟。"""

import os
import unittest
from datetime import datetime, timedelta
from unittest import mock
from zoneinfo import ZoneInfo

from todo_cli.dates import _parse_chinese_datetime, day_range, parse_due, parse_remind
from todo_cli.errors import InputError

ZONE = ZoneInfo("Asia/Shanghai")
NOW = datetime(2026, 5, 6, 14, tzinfo=ZONE)  # 周三


def ms(day, hour=0, minute=0):
    return int(NOW.replace(day=day, hour=hour, minute=minute).timestamp() * 1000)


class DateTest(unittest.TestCase):
    def setUp(self):
        timezone = mock.patch.dict(os.environ, {"TODO_CLI_TZ": "Asia/Shanghai"})
        timezone.start()
        self.addCleanup(timezone.stop)
        clock = mock.patch("todo_cli.dates.datetime", wraps=datetime)
        self.clock = clock.start()
        self.addCleanup(clock.stop)
        self.clock.now.return_value = NOW

    def test_calendar_weeks_for_titles_and_due(self):
        for word, day in (
            ("周一", 11),
            ("周三", 13),
            ("周五", 8),
            ("周天", 10),
            ("本周一", 4),
            ("本周三", 6),
            ("本周日", 10),
            ("下周一", 11),
            ("下周三", 13),
            ("下周日", 17),
            ("下下周一", 18),
            ("下下周五", 22),
            ("下下星期天", 24),
        ):
            with self.subTest(word=word):
                self.assertEqual(parse_due(word), ms(day))
                self.assertEqual(_parse_chinese_datetime(word + "开会", NOW), ("开会", ms(day), 0))

    def test_week_boundaries(self):
        for offset in range(7):
            self.clock.now.return_value = NOW.replace(day=4 + offset)
            for name, day in (
                ("this-monday", 4),
                ("next-monday", 11),
                ("next-sunday", 17),
                ("本周", 4),
                ("下周", 11),
                ("下下周", 18),
            ):
                with self.subTest(offset=offset, name=name):
                    self.assertEqual(parse_due(name), ms(day))
        self.clock.now.return_value = datetime(2026, 12, 31, tzinfo=ZONE)
        self.assertEqual(parse_due("下周一"), parse_due("2027-01-04"))
        self.assertEqual(parse_due("next-monday"), parse_due("01/04"))

    def test_due_compatibility_and_errors(self):
        for value, day in (
            ("today", 6),
            ("明天", 7),
            ("大后天", 9),
            ("+3", 9),
            ("-1", 5),
            ("2026/5/7", 7),
            (" 05-06 ", 6),
        ):
            self.assertEqual(parse_due(value), ms(day))
        for invalid in (" ", "2026-02-29", "13/20", "+9999999999", "next-funday", "本周八"):
            with self.subTest(invalid=invalid), self.assertRaises(InputError):
                parse_due(invalid)

    def test_chinese_clocks(self):
        for text, day, hour, minute in (
            ("下下周一下午两点半", 18, 14, 30),
            ("下周一早上八点", 11, 8, 0),
            ("本周三中午一点", 6, 13, 0),
            ("明天下午三点一刻", 7, 15, 15),
            ("明天上午十点零五分", 7, 10, 5),
            ("明晚九点四十五分", 7, 21, 45),
            ("明天二十三点五十九分", 7, 23, 59),
            ("明早上七点钟", 7, 7, 0),
            ("明天十六时三十分", 7, 16, 30),
            ("早 8:30", 7, 8, 30),
            ("今天 9：30", 6, 9, 30),
            ("下午3点30", 6, 15, 30),
            ("今晚十二点", 7, 0, 0),
            ("明天凌晨十二点半", 7, 0, 30),
        ):
            with self.subTest(text=text):
                self.assertEqual(
                    _parse_chinese_datetime(text + "开会", NOW),
                    ("开会", ms(day), ms(day, hour, minute)),
                )

    def test_does_not_remove_unrelated_words(self):
        for title in ("买早餐", "早点睡觉", "提前准备早会", "早一点出门", "买一点水果", "三点建议"):
            with self.subTest(title=title):
                self.assertEqual(_parse_chinese_datetime(title, NOW), (title, 0, 0))
                self.assertEqual(_parse_chinese_datetime("明天" + title, NOW), (title, ms(7), 0))
        self.assertEqual(_parse_chinese_datetime("明天九点一对一", NOW), ("一对一", ms(7), ms(7, 9)))
        self.assertEqual(
            _parse_chinese_datetime("明天讨论明天的计划", NOW), ("讨论明天的计划", ms(7), 0)
        )

    def test_relative_minutes_and_hours(self):
        self.clock.now.return_value = now = NOW.replace(hour=23, minute=50, second=12)
        for word, minutes in (
            ("15分钟后", 15),
            ("半小时后", 30),
            ("三十分钟后", 30),
            ("两个小时后", 120),
            ("一个半小时后", 90),
            ("1.5小时后", 90),
            ("一小时二十分钟后", 80),
        ):
            with self.subTest(word=word):
                expected = int((now + timedelta(minutes=minutes)).timestamp() * 1000)
                self.assertEqual(_parse_chinese_datetime(word + "休息", now), ("休息", ms(7), expected))
                self.assertEqual(parse_remind(word), expected)
        self.assertEqual(parse_remind("+30m"), parse_remind("半小时后"))
        self.assertEqual(parse_remind("+2h"), parse_remind("两个小时后"))

    def test_explicit_reminder(self):
        self.assertEqual(parse_remind("09:30"), ms(7, 9, 30))
        self.assertEqual(parse_remind("09:30", ms(6)), ms(6, 9, 30))
        self.assertEqual(parse_remind("下午两点半", ms(10)), ms(10, 14, 30))
        self.assertEqual(parse_remind("2026-05-08T08:30", ms(10)), ms(8, 8, 30))
        for invalid in (" ", "24:30", "09:60", "二十五点", "三点六十分", "2026-04-31 08:20"):
            with self.subTest(invalid=invalid), self.assertRaises(InputError):
                parse_remind(invalid)

    def test_dst_relative_time_and_nonexistent_wall_clock(self):
        zone = ZoneInfo("America/Los_Angeles")
        now = datetime(2026, 3, 8, 1, 30, tzinfo=zone)
        expected = int(now.replace(hour=3).timestamp() * 1000)
        self.assertEqual(
            _parse_chinese_datetime("一小时后跑步", now), ("跑步", day_range(now)[0], expected)
        )
        with self.assertRaises(InputError):
            _parse_chinese_datetime("今天02:30跑步", now)
