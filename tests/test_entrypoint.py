"""薄入口的真实进程兼容测试。"""

from __future__ import annotations

import io
import json
import subprocess
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from todo_cli import __version__, cli
from todo_cli.client import ApiError, AuthError, TransportError
from todo_cli.credentials import CredentialError, Credentials


ROOT = Path(__file__).resolve().parent.parent


class EntrypointTest(unittest.TestCase):
    def test_version_from_both_entrypoints_is_local(self):
        for entry in (["todo.py"], ["-m", "todo_cli"]):
            for flags in (["--version"], ["--json", "--version"], ["--version", "--json"]):
                with self.subTest(entry=entry, flags=flags):
                    result = subprocess.run(
                        [sys.executable, *entry, *flags], cwd=ROOT, capture_output=True, text=True, check=True,
                    )
                    if "--json" in flags:
                        self.assertEqual(json.loads(result.stdout), {
                            "ok": True, "command": "version", "version": __version__, "warnings": [],
                        })
                    else:
                        self.assertEqual(result.stdout.strip(), f"todo-cli {__version__}")

    def test_help_does_not_require_credentials_or_network(self):
        result = subprocess.run(
            [sys.executable, str(ROOT / "todo.py"), "--help"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Todo清单 CLI", result.stdout)
        self.assertIn("add", result.stdout)

    def test_doctor_checks_cloud_version_only_and_reports_credential_metadata(self):
        service = mock.Mock()
        service.credentials = Credentials(
            "test-secret", 42, source="creds_file", file_mtime=1_768_000_000,
        )
        service.client.get_current_version.return_value = 7
        stdout = io.StringIO()
        with (
            mock.patch.object(cli, "get_service", return_value=service),
            mock.patch.object(cli, "_installed_app_version", return_value="4.1.1"),
            redirect_stdout(stdout),
        ):
            cli.entrypoint(["doctor"])

        self.assertIn("macOS 应用版本: 4.1.1", stdout.getvalue())
        self.assertIn("凭证来源: creds_file", stdout.getvalue())
        self.assertIn("凭证文件更新时间", stdout.getvalue())
        self.assertIn("云端鉴权: 通过", stdout.getvalue())
        self.assertNotIn("test-secret", stdout.getvalue())
        self.assertEqual(service.mock_calls, [mock.call.client.get_current_version()])

    def test_doctor_distinguishes_remote_failures_without_echoing_details(self):
        errors = [
            (AuthError("test-secret"), "凭证已失效"),
            (TransportError("test-secret"), "云端连接失败"),
            (ApiError("test-secret"), "接口返回异常"),
        ]
        for error, message in errors:
            with self.subTest(error=type(error).__name__):
                service = mock.Mock()
                service.credentials = Credentials("test-secret", 42, source="env")
                service.client.get_current_version.side_effect = error
                stdout = io.StringIO()
                stderr = io.StringIO()
                with (
                    mock.patch.object(cli, "get_service", return_value=service),
                    mock.patch.object(cli, "_installed_app_version", return_value=None),
                    redirect_stdout(stdout),
                    redirect_stderr(stderr),
                    self.assertRaises(SystemExit) as result,
                ):
                    cli.entrypoint(["doctor"])

                self.assertEqual(result.exception.code, 1)
                self.assertIn("macOS 应用版本: 未检测到", stdout.getvalue())
                self.assertIn("凭证来源: env", stdout.getvalue())
                self.assertNotIn("凭证文件更新时间", stdout.getvalue())
                self.assertIn(message, stderr.getvalue())
                self.assertNotIn("test-secret", stdout.getvalue() + stderr.getvalue())

    def test_doctor_preserves_local_credential_error(self):
        stdout = io.StringIO()
        stderr = io.StringIO()
        with (
            mock.patch.object(cli, "get_service", side_effect=CredentialError("凭证文件权限过宽")),
            mock.patch.object(cli, "_installed_app_version", return_value="4.1.1"),
            redirect_stdout(stdout),
            redirect_stderr(stderr),
            self.assertRaises(SystemExit) as result,
        ):
            cli.entrypoint(["doctor"])

        self.assertEqual(result.exception.code, 1)
        self.assertIn("凭证来源: 未能加载", stdout.getvalue())
        self.assertIn("凭证文件权限过宽", stderr.getvalue())


if __name__ == "__main__":
    unittest.main(verbosity=2)
