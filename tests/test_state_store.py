"""PrivateStore 离线测试。所有状态均位于临时目录中。"""

import multiprocessing
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from todo_cli.errors import DomainError
from todo_cli.state_store import PrivateStore


def _contend(root):
    store = PrivateStore(root)
    with store.lock("other"):
        store.write("other", {"ok": True})
    try:
        with store.lock("job"):
            raise AssertionError("同名锁被重复获取")
    except DomainError:
        pass


class PrivateStoreTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.root = self.home / "private"
        self.state = self.root / "state"
        self.path = self.state / "job.json"
        self.store = PrivateStore(self.root)

    def test_default_location_and_missing_reads(self):
        with mock.patch.object(Path, "home", return_value=self.home):
            store = PrivateStore()
            self.assertIsNone(store.read("job"))
            self.assertEqual(store.keys(""), [])
            self.assertEqual(list(self.home.iterdir()), [])
            store.write("job", {})
            self.assertTrue((self.home / ".local/share/todo-cli/state/job.json").is_file())
        self.root.mkdir(mode=0o700)
        self.assertIsNone(self.store.read("job"))
        self.assertEqual(self.store.keys("job"), [])
        self.assertFalse(self.state.exists())

    def test_round_trip_permissions_prefix_and_replacement(self):
        data = {"文本": [None, True, 1.5, {"sha256": "sample"}]}
        for key in ("job_Z-9", "job", "job_A", "x" * 180, "-"):
            self.store.write(key, data)
            self.assertEqual(PrivateStore(self.root).read(key), data)
        self.assertIsNone(self.store.read("absent"))
        self.assertEqual(self.store.keys("job"), ["job", "job_A", "job_Z-9"])
        before = self.path.stat().st_ino
        self.store.write("job", {})
        self.assertNotEqual(before, self.path.stat().st_ino)
        self.assertEqual(self.store.read("job"), {})
        for path in (self.root, self.state, *self.state.iterdir()):
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o700 if path.is_dir() else 0o600)

    def test_invalid_keys_and_prefixes(self):
        for key in ("", "..", "/x", "a/b", "a.b", "a\n", "a\0", "中文", "１", "a" * 181, 1, None):
            with self.subTest(key=key):
                with self.assertRaises(DomainError):
                    self.store.read(key)
                with self.assertRaises(DomainError):
                    self.store.write(key, {})
                with self.assertRaises(DomainError), self.store.lock(key):
                    self.fail("无效键获得了锁")
                if key != "":
                    with self.assertRaises(DomainError):
                        self.store.keys(key)
        self.assertFalse(self.root.exists())

    def test_invalid_payloads_do_not_replace_existing_data(self):
        self.store.write("job", {"n": 1})
        for value in ([], None, {1: 2}, {"x": (1,)}, {"n": float("nan")}, {"x": object()}):
            with self.assertRaises(DomainError):
                self.store.write("job", value)
        self.assertEqual(self.store.read("job"), {"n": 1})

    def assert_rejected(self, store):
        with self.assertRaises(DomainError):
            store.read("job")
        with self.assertRaises(DomainError):
            store.keys("j")
        with self.assertRaises(DomainError):
            store.write("job", {})

    def test_corruption_wrong_key_and_size_limit(self):
        self.store.write("job", {"n": 1})
        raw = self.path.read_bytes()
        self.store.write("other", {})
        for bad in (
            b"",
            b"\xff",
            b"[]",
            b"{",
            b"{}",
            raw.replace(b'"n":1', b'"n":2'),
            (self.state / "other.json").read_bytes(),
        ):
            self.path.write_bytes(bad)
            self.assert_rejected(self.store)
            self.assertEqual(self.path.read_bytes(), bad)
            self.assertEqual(self.store.keys("other"), ["other"])
        self.path.write_bytes(raw)
        with mock.patch("todo_cli.state_store._MAX_BYTES", len(raw) - 1):
            self.assert_rejected(self.store)

    def test_directory_permissions_symlinks_and_traversal(self):
        self.store.write("job", {})
        for directory in (self.root, self.state):
            directory.chmod(0o755)
            self.assert_rejected(self.store)
            directory.chmod(0o700)
        alias = self.home / "alias"
        alias.symlink_to(self.root, target_is_directory=True)
        for root in (alias, alias / "child", self.root / ".." / "private"):
            self.assert_rejected(PrivateStore(root))
        self.state.rename(self.root / "target")
        self.state.symlink_to(self.root / "target", target_is_directory=True)
        self.assert_rejected(self.store)
        with self.assertRaises(DomainError), self.store.lock("job"):
            self.fail("通过符号链接获得了锁")

    def test_file_permissions_links_fifo_and_dangling_symlink(self):
        self.store.write("job", {})
        self.path.chmod(0o644)
        self.assert_rejected(self.store)
        self.path.chmod(0o600)
        target = self.home / "target"
        self.path.rename(target)
        os.link(target, self.path)
        self.assert_rejected(self.store)
        self.path.unlink()
        self.path.symlink_to(target)
        self.assert_rejected(self.store)
        target.unlink()
        self.assert_rejected(self.store)
        self.path.unlink()
        os.mkfifo(self.path, 0o600)
        self.assert_rejected(self.store)

    def test_replace_and_fsync_errors_are_redacted_and_cleaned_up(self):
        self.store.write("job", {"old": True})
        for function in ("replace", "fsync"):
            with mock.patch("todo_cli.state_store.os." + function, side_effect=OSError("sensitive")):
                with self.assertRaises(DomainError) as error:
                    self.store.write("job", {"new": True})
            self.assertNotIn("sensitive", str(error.exception))
            self.assertIsNone(error.exception.__cause__)
            self.assertTrue(error.exception.__suppress_context__)
            self.assertEqual(list(self.state.iterdir()), [self.path])
            self.assertEqual(self.store.read("job"), {"old": True})

    def test_sync_file_before_replace_then_directory(self):
        self.store.write("job", {})
        events = []
        sync, replace = os.fsync, os.replace

        def record_sync(fd):
            events.append("directory" if stat.S_ISDIR(os.fstat(fd).st_mode) else "file")
            sync(fd)

        def record_replace(*args, **kwargs):
            events.append("replace")
            replace(*args, **kwargs)

        with (
            mock.patch.object(os, "fsync", record_sync),
            mock.patch.object(os, "replace", record_replace),
        ):
            self.store.write("job", {"n": 2})
        self.assertEqual(events, ["file", "replace", "directory"])

    def test_operation_lock_is_independent_and_cross_process(self):
        with self.store.lock("job"):
            self.assertIsNone(self.store.read("job"))
            self.store.write("job", {"n": 3})
            self.store.write("extra", {})
            self.assertEqual(self.store.read("job"), {"n": 3})
            self.assertEqual(self.store.keys(""), ["extra", "job"])
            with self.assertRaises(DomainError), PrivateStore(self.root).lock("job"):
                self.fail("进程内重复获得了锁")
            child = multiprocessing.get_context("spawn").Process(target=_contend, args=(self.root,))
            child.start()
            child.join(10)
            if child.is_alive():
                child.terminate()
                child.join()
                self.fail("锁冲突导致进程阻塞")
            self.assertEqual(child.exitcode, 0)
            self.assertEqual(self.store.read("other"), {"ok": True})
        with self.assertRaisesRegex(ValueError, "caller"), self.store.lock("job"):
            raise ValueError("caller")
        with self.store.lock("job"):
            self.assertEqual(self.store.read("job"), {"n": 3})

    def test_unsafe_lock_file(self):
        with self.store.lock("job"):
            (lock,) = self.state.iterdir()
            self.assertEqual(stat.S_IMODE(lock.stat().st_mode), 0o600)
        lock.chmod(0o644)
        with self.assertRaises(DomainError), self.store.lock("job"):
            self.fail("锁权限过宽")
        lock.unlink()
        lock.symlink_to(self.home / "missing")
        with self.assertRaises(DomainError), self.store.lock("job"):
            self.fail("锁是符号链接")
        self.assertFalse((self.home / "missing").exists())


if __name__ == "__main__":
    unittest.main()
