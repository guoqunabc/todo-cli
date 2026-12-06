"""CLI 写命令的统一成功语义与删除字段测试。"""

from __future__ import annotations

import io
import unittest
from contextlib import redirect_stderr, redirect_stdout
from types import SimpleNamespace
from unittest import mock

from todo_cli import cli
from todo_cli.credentials import Credentials
from todo_cli.domain import MutationOutcome


class CliMutationTest(unittest.TestCase):
    def test_add_reports_cloud_success_when_refresh_warning_exists(self):
        service = mock.Mock()
        service.credentials = Credentials("token", 7, source="test")
        service.mutate.return_value = MutationOutcome(
            task_id="generated",
            version=4,
            verified=False,
            warning="云端已提交，但缓存刷新失败: offline",
        )
        args = SimpleNamespace(
            content="买牛奶",
            due=None,
            remind=None,
            no_parse=True,
            cat=None,
            describe=None,
            difficulty=0,
            sublist=None,
        )
        stdout = io.StringIO()
        stderr = io.StringIO()
        with (
            mock.patch.object(cli, "get_service", return_value=service),
            mock.patch.object(cli, "gen_task_id", return_value="generated"),
            redirect_stdout(stdout),
            redirect_stderr(stderr),
        ):
            cli.cmd_add(args)

        self.assertIn("云端已新增", stdout.getvalue())
        self.assertIn("状态核验待后续刷新", stdout.getvalue())
        self.assertIn("缓存刷新失败", stderr.getvalue())
        service.mutate.assert_called_once()

    def test_rm_sets_all_server_delete_semantics(self):
        original = {"taskId": "t1", "taskContent": "旧任务", "delete": False}
        captured = {}
        service = mock.Mock()
        service.snapshot_full.return_value = [original]

        def mutate(task, verify):
            captured.update(task)
            self.assertTrue(verify([{"taskId": "t1", "delete": True}]))
            return MutationOutcome("t1", 5, True)

        service.mutate.side_effect = mutate
        args = SimpleNamespace(task_id="t1", force=True)
        with (
            mock.patch.object(cli, "get_service", return_value=service),
            redirect_stdout(io.StringIO()),
        ):
            cli.cmd_rm(args)

        self.assertEqual(captured["status"], "delete")
        self.assertIs(captured["delete"], True)
        self.assertIs(captured["deleting"], True)

    def test_rm_cancel_does_not_push(self):
        service = mock.Mock()
        service.snapshot_full.return_value = [{"taskId": "t1", "taskContent": "旧任务"}]
        args = SimpleNamespace(task_id="t1", force=False)
        with (
            mock.patch.object(cli, "get_service", return_value=service),
            mock.patch.object(cli, "confirm", return_value=False),
            redirect_stdout(io.StringIO()),
        ):
            cli.cmd_rm(args)

        service.mutate.assert_not_called()


if __name__ == "__main__":
    unittest.main(verbosity=2)
