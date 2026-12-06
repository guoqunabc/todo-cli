"""中文时间词解析的单元测试。

固定参考时刻 = 2026-05-06 (周三) 14:00 +08:00，
覆盖：日期词、时段词、HH:MM、X 点、隐含时段、HH:MM 已过、无时间词。
"""

from __future__ import annotations

import os
import subprocess
import sys
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from io import StringIO
from pathlib import Path
from unittest import mock

# 让 tests/ 能 import 上层 todo.py
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from todo import _parse_chinese_datetime  # type: ignore[import-not-found] # noqa: E402
from todo_cli import cli
from todo_cli.domain import InputError, day_range, fmt_date, fmt_time, local_timezone, parse_due, parse_remind


TZ = timezone(timedelta(hours=8))
NOW = datetime(2026, 5, 6, 14, 0, tzinfo=TZ)  # 周三下午 2 点


def _ymd(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, TZ).strftime("%Y-%m-%d") if ms else ""


def _hm(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, TZ).strftime("%H:%M") if ms else ""


class ParseChineseDatetimeTest(unittest.TestCase):

    def assertParse(self, text, expected_content, expected_due=None, expected_remind=None):
        content, due_ms, remind_ms = _parse_chinese_datetime(text, NOW)
        self.assertEqual(content, expected_content, f"text={text!r}")
        self.assertEqual(_ymd(due_ms), expected_due or "", f"due for {text!r}")
        if expected_remind is None:
            self.assertEqual(remind_ms, 0, f"remind for {text!r} should be 0")
        else:
            actual = f"{_ymd(remind_ms)} {_hm(remind_ms)}".strip()
            self.assertEqual(actual, expected_remind, f"remind for {text!r}")

    # ----- 日期词 -----
    def test_today(self):
        self.assertParse("今天写日报", "写日报", "2026-05-06")

    def test_tomorrow(self):
        self.assertParse("明天复盘项目", "复盘项目", "2026-05-07")

    def test_after_tomorrow(self):
        self.assertParse("后天交给老板", "交给老板", "2026-05-08")

    def test_three_days_later(self):
        self.assertParse("大后天体检", "体检", "2026-05-09")

    # ----- 周 X / 下周 X -----
    def test_next_week(self):
        # NOW=周三，下周三 = 5-13
        self.assertParse("下周三 GR 对齐", "GR 对齐", "2026-05-13")

    def test_this_week_future_day(self):
        # NOW=周三，"周五" = 本周五 5-08
        self.assertParse("周五交方案", "交方案", "2026-05-08")

    def test_weekday_today_means_next_week(self):
        # NOW=周三，"周三" 已经是今天 → 取下个周三
        self.assertParse("周三例会", "例会", "2026-05-13")

    # ----- HH:MM 格式 -----
    def test_hhmm_future_today(self):
        # NOW=14:00, "23:50 提交日报" → 今天 23:50
        self.assertParse("23:50 提交日报", "提交日报", "2026-05-06", "2026-05-06 23:50")

    def test_hhmm_past_today_rolls_to_tomorrow(self):
        # NOW=14:00, "9:30" 已过 → 推到明天
        self.assertParse("9:30 同步会", "同步会", "2026-05-07", "2026-05-07 09:30")

    # ----- X 点 / X 点 Y 分 / X 点半 -----
    def test_x_dian(self):
        # NOW=14:00, "9 点" 已过 → 明天 9:00
        self.assertParse("9 点开会", "开会", "2026-05-07", "2026-05-07 09:00")

    def test_x_dian_y_fen(self):
        self.assertParse("明天 9 点 30 分对齐", "对齐", "2026-05-07", "2026-05-07 09:30")

    def test_x_dian_ban(self):
        self.assertParse("明天 9 点半对齐", "对齐", "2026-05-07", "2026-05-07 09:30")

    # ----- 时段 + 时刻 -----
    def test_evening_hhmm(self):
        # "晚上 9:30" → 21:30
        self.assertParse("晚上 9:30 复盘", "复盘", "2026-05-06", "2026-05-06 21:30")

    def test_afternoon_x_dian(self):
        # "下午 3 点" → 15:00
        self.assertParse("下午 3 点开评审", "开评审", "2026-05-06", "2026-05-06 15:00")

    def test_noon(self):
        # NOW=14:00，今天中午 12 点已过 → 推到明天
        self.assertParse("中午 12 点吃饭", "吃饭", "2026-05-07", "2026-05-07 12:00")

    def test_period_only_no_time(self):
        # "明天上午"无具体时刻 → 默认 09:00
        self.assertParse("明天上午开 GR", "开 GR", "2026-05-07", "2026-05-07 09:00")

    # ----- 隐含时段（关键 case） -----
    def test_today_evening_implies_pm(self):
        # "今晚 9:30" → 今天 21:30，不是 09:30
        self.assertParse("今晚 9:30 复盘本周", "复盘本周", "2026-05-06", "2026-05-06 21:30")

    def test_tomorrow_morning_implies_am(self):
        # "明早 8 点" → 明天 08:00
        self.assertParse("明早 8 点开会", "开会", "2026-05-07", "2026-05-07 08:00")

    def test_today_morning_implies_am(self):
        self.assertParse("今晨 6 点跑步", "跑步", "2026-05-06", "2026-05-06 06:00")

    # ----- 无时间词：原样返回 -----
    def test_no_time_words(self):
        self.assertParse("买牛奶", "买牛奶")

    def test_only_punctuation_after_strip(self):
        # 时间词剔除后结尾标点应清掉
        content, _, _ = _parse_chinese_datetime("明天的事，", NOW)
        self.assertEqual(content, "的事")

    # ----- 显式 24h 时间不被时段干扰 -----
    def test_24h_time_keeps_value(self):
        # "晚上 21:30" 不应再 +12 = 33:30
        self.assertParse("晚上 21:30 X", "X", "2026-05-06", "2026-05-06 21:30")


class TimezoneTest(unittest.TestCase):
    @mock.patch.dict(os.environ, {"TODO_CLI_TZ": "America/Los_Angeles"})
    def test_day_range_uses_both_midnight_offsets(self):
        zone = local_timezone()
        for month, day, expected_hours in ((3, 8, 23), (11, 1, 25)):
            with self.subTest(month=month, day=day):
                start, end = day_range(datetime(2026, month, day, 12, tzinfo=zone))
                self.assertEqual(end - start, expected_hours * 3_600_000)
                self.assertEqual(start, parse_due(f"2026-{month:02d}-{day:02d}"))

    @mock.patch.dict(os.environ, {"TODO_CLI_TZ": "America/Los_Angeles"})
    def test_reminder_uses_offset_at_scheduled_time(self):
        due = parse_due("2026-03-08")
        expected = int(datetime(2026, 3, 8, 10, 30, tzinfo=timezone.utc).timestamp() * 1000)
        self.assertEqual(parse_remind("03:30", due), expected)
        self.assertEqual(parse_remind("2026-03-08 03:30"), expected)
        self.assertEqual(fmt_time(expected), "2026-03-08 03:30")
        now = datetime(2026, 3, 7, 12, tzinfo=local_timezone())
        self.assertEqual(_parse_chinese_datetime("明天 03:30 提醒", now), ("提醒", due, expected))

    @mock.patch.dict(os.environ, {"TODO_CLI_TZ": "America/Los_Angeles"})
    def test_overdue_counts_calendar_dates_after_short_day(self):
        service = mock.Mock()
        service.snapshot_fetch.return_value = [
            {"taskId": "test", "taskContent": "过期待办", "todoTime": parse_due("2026-03-08")},
        ]
        stdout = StringIO()
        with (
            mock.patch.object(cli, "datetime", wraps=datetime) as clock,
            mock.patch.object(cli, "get_service", return_value=service),
            mock.patch.object(cli, "_categories", return_value={}),
            redirect_stdout(stdout),
        ):
            clock.now.return_value = datetime(2026, 3, 9, 12, tzinfo=local_timezone())
            cli.main(["overdue"])
        self.assertIn("过期待办  ⏳ 1 天", stdout.getvalue())

    @mock.patch.dict(os.environ, {"TODO_CLI_TZ": "Asia/Shanghai"})
    def test_date_and_display_use_configured_timezone(self):
        due = parse_due("2026-06-01")
        expected = int(datetime(2026, 5, 31, 16, tzinfo=timezone.utc).timestamp() * 1000)
        self.assertEqual(due, expected)
        self.assertEqual(fmt_date(due), "2026-06-01")

    @mock.patch.dict(os.environ, {"TODO_CLI_TZ": "Invalid/Zone"})
    def test_invalid_timezone_has_configuration_error(self):
        with self.assertRaisesRegex(InputError, "TODO_CLI_TZ"):
            parse_due("2026-06-01")

    def test_system_timezone_retains_dst_rules_without_override(self):
        result = subprocess.run(
            [
                sys.executable, "-c",
                "from todo_cli.domain import parse_due\n"
                "print(parse_due('2026-03-09') - parse_due('2026-03-08'))",
            ],
            cwd=Path(__file__).resolve().parent.parent,
            env={**os.environ, "TZ": "America/Los_Angeles", "TODO_CLI_TZ": ""},
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(int(result.stdout), 23 * 3_600_000)


if __name__ == "__main__":
    unittest.main(verbosity=2)
