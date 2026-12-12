"""子任务解析与展示测试。"""

from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import todo  # type: ignore[import-not-found] # noqa: E402
from todo import _sublist_progress, render_table  # type: ignore[import-not-found] # noqa: E402


class SubtasksTest(unittest.TestCase):

    def test_parse_sublist_returns_status_and_title(self):
        raw = "- [x]整理会议重点[end] -- [ ]完善产品方案[end] -- [ ]准备项目复盘"

        self.assertTrue(hasattr(todo, "_parse_sublist"))
        self.assertEqual(
            todo._parse_sublist(raw),
            [
                (True, "整理会议重点"),
                (False, "完善产品方案"),
                (False, "准备项目复盘"),
            ],
        )

    def test_sublist_progress_reuses_parsed_items(self):
        raw = "- [x]A[end] -- [ ]B[end] -- [x]C"

        self.assertEqual(_sublist_progress(raw), "[2/3]")

    @mock.patch.dict(os.environ, {"TODO_CLI_TZ": "Asia/Shanghai"})
    def test_render_table_can_expand_subtasks(self):
        task = {
            "taskId": "tid_1234567ABC123_1782721032769",
            "complete": False,
            "todoTime": 1783008000000,
            "reminderTime": 0,
            "taskContent": "初稿框架",
            "standbyInt1": 0,
            "standbyStr2": "- [ ]提炼重点意见[end] -- [x]打磨叙事",
        }

        rendered = render_table([task], show_subtasks=True)

        self.assertIn("ABC123  · 2026-07-03  [1/2]  初稿框架", rendered)
        self.assertIn("    - [ ] 提炼重点意见", rendered)
        self.assertIn("    - [x] 打磨叙事", rendered)


if __name__ == "__main__":
    unittest.main(verbosity=2)
