"""凭证优先级、损坏文件 fail-fast 和来源标记测试。"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from todo_cli import credentials
from todo_cli.credentials import CredentialError, Credentials


class CredentialsTest(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.creds_path = Path(self.temp_dir.name) / "creds.json"

    def test_complete_env_wins_and_reports_source(self):
        env = {
            "TODO_CLI_TOKEN": "abc123",
            "TODO_CLI_USER_ID": "42",
            "TODO_CLI_USER_NAME": "测试用户",
        }
        with mock.patch.dict(os.environ, env, clear=True):
            result = credentials.load_credentials()

        self.assertEqual(result, Credentials("abc123", 42, "测试用户", "env"))

    def test_partial_env_fails_fast(self):
        with mock.patch.dict(os.environ, {"TODO_CLI_TOKEN": "abc"}, clear=True):
            with self.assertRaises(CredentialError):
                credentials.load_credentials()

    def test_missing_file_allows_leveldb_fallback(self):
        expected = Credentials("legacy", 8, "", "LevelDB")
        with (
            mock.patch.dict(os.environ, {}, clear=True),
            mock.patch.object(credentials, "CREDS_FILE", self.creds_path),
            mock.patch.object(credentials, "_load_from_leveldb", return_value=expected) as fallback,
        ):
            result = credentials.load_credentials()

        self.assertEqual(result, expected)
        fallback.assert_called_once_with()

    def test_existing_broken_file_does_not_fall_back(self):
        self.creds_path.write_text("{broken")
        os.chmod(self.creds_path, 0o600)
        with (
            mock.patch.dict(os.environ, {}, clear=True),
            mock.patch.object(credentials, "CREDS_FILE", self.creds_path),
            mock.patch.object(credentials, "_load_from_leveldb") as fallback,
        ):
            with self.assertRaises(CredentialError):
                credentials.load_credentials()

        fallback.assert_not_called()

    def test_insecure_file_mode_is_rejected(self):
        self.creds_path.write_text(json.dumps({"token": "abc", "userId": 7}))
        os.chmod(self.creds_path, 0o644)

        with self.assertRaises(CredentialError):
            credentials._load_from_creds_file(self.creds_path)


    def test_credential_file_reports_modification_time(self):
        self.creds_path.write_text(json.dumps({"token": "abc", "userId": 7}))
        self.creds_path.chmod(0o600)
        modified = 1_768_000_000
        os.utime(self.creds_path, (modified, modified))

        loaded = credentials._load_from_creds_file(self.creds_path)
        self.assertEqual(loaded.source, "creds_file")
        self.assertEqual(loaded.file_mtime, modified)

    def test_dangling_symlink_is_rejected(self):
        self.creds_path.symlink_to(self.creds_path.with_name("missing.json"))

        with self.assertRaisesRegex(CredentialError, "符号链接"):
            credentials._load_from_creds_file(self.creds_path)



if __name__ == "__main__":
    unittest.main(verbosity=2)
