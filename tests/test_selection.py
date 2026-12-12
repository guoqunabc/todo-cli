"""选择任务时不得把 ID 片段当作唯一命中。"""

import unittest

from todo_cli.errors import AmbiguousTaskError, InputError, TaskNotFoundError
from todo_cli.selection import find_task, short_id


class SelectionTest(unittest.TestCase):
    def setUp(self):
        self.first = {"taskId": "tid_72AbC123_1234567890123", "taskContent": "写日报"}
        self.second = {"taskId": "tid_72xy0009_9876543210123", "taskContent": "复盘 GR"}
        self.tasks = [self.first, self.second]

    def test_display_code(self):
        self.assertEqual(short_id(self.first["taskId"]), "AbC123")
        self.assertEqual(short_id("tid_100123456_112"), "123456")
        for other in ("abc", "tid_AbC123_12", "tid_72AbC123_12extra"):
            self.assertEqual(short_id(other), other)

    def test_priority_and_case(self):
        mention = {"taskId": "legacy", "taskContent": "引用 AbC123"}
        tasks = [mention, *self.tasks]
        self.assertIs(find_task(tasks, self.first["taskId"]), self.first)
        self.assertIs(find_task(tasks, " AbC123\n"), self.first)
        self.assertIs(find_task(tasks, "gr"), self.second)
        self.assertIs(find_task(tasks, "legacy"), mention)
        with self.assertRaises(TaskNotFoundError):
            find_task(self.tasks, "abc123")

    def test_id_substrings_never_choose_an_id(self):
        for part in ("AbC", "72AbC1", "123456", "890123", "tid_72AbC123", "1234567890123"):
            with self.subTest(part=part), self.assertRaises(TaskNotFoundError):
                find_task(self.tasks, part)
        self.second["taskContent"] = "AbC 项目"
        self.assertIs(find_task(self.tasks, "AbC"), self.second)

    def test_empty_query(self):
        for query in ("", "  \t\n", "　"):
            with self.assertRaises(InputError):
                find_task([self.first], query)

    def test_deleted_id_does_not_fall_back_to_another_title(self):
        self.second["taskContent"] = self.first["taskId"]
        for flags in ({"delete": True}, {"deleting": True}, {"status": "delete"}):
            for query in (self.first["taskId"], "AbC123", "写日报"):
                with self.subTest(flags=flags, query=query), self.assertRaises(TaskNotFoundError):
                    find_task([dict(self.first, **flags), self.second], query)

    def test_unique_live_match_and_undo(self):
        self.first["complete"] = True
        deleted = dict(self.first, taskId="tid_72AbC123_222", delete=True)
        for query in ("AbC123", "写日报"):
            self.assertIs(find_task([deleted, self.first], query), self.first)

    def test_ambiguity_is_not_resolved_by_order(self):
        duplicate = dict(self.first, taskId="tid_72AbC123_222", complete=True)
        for query in ("AbC123", "日报"):
            with self.subTest(query=query), self.assertRaises(AmbiguousTaskError) as error:
                find_task([*self.tasks, duplicate], query)
            self.assertEqual(error.exception.candidates, [self.first, duplicate])
