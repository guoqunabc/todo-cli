"""Todo清单 asar 改造脚本测试。"""

from __future__ import annotations

import importlib.util
import tempfile
import unittest
from pathlib import Path


SCRIPT_PATH = Path(__file__).resolve().parent.parent / "scripts" / "patch-asar.py"
SPEC = importlib.util.spec_from_file_location("patch_asar", SCRIPT_PATH)
assert SPEC and SPEC.loader
patch_asar = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(patch_asar)


class PatchAsarTest(unittest.TestCase):

    def test_resolve_asar_path_prefers_current_app_asar(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            app_bundle = Path(temp_dir) / "Todo清单.app"
            resources = app_bundle / "Contents" / "Resources"
            resources.mkdir(parents=True)
            current = resources / "app.asar"
            legacy = resources / "app-arm64.asar"
            current.touch()
            legacy.touch()

            resolved = patch_asar.resolve_asar_path(None, app_bundle)

            self.assertEqual(resolved, current)

    def test_resolve_asar_path_falls_back_to_legacy_name(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            app_bundle = Path(temp_dir) / "Todo清单.app"
            resources = app_bundle / "Contents" / "Resources"
            resources.mkdir(parents=True)
            legacy = resources / "app-arm64.asar"
            legacy.touch()

            resolved = patch_asar.resolve_asar_path(None, app_bundle)

            self.assertEqual(resolved, legacy)

    def test_resolve_asar_path_honors_explicit_path(self):
        explicit = Path("/tmp/custom-todo.asar")

        resolved = patch_asar.resolve_asar_path(str(explicit), Path("/unused"))

        self.assertEqual(resolved, explicit)

    def test_inject_code_supports_current_release_anchors(self):
        code = (
            f"before async function St(){{prefix{patch_asar.ANCHOR_1}}}"
            f"middle{patch_asar.ANCHOR_2}after"
        )

        patched = patch_asar.inject_code(code)

        self.assertIn(patch_asar.MARKER, patched)
        self.assertEqual(patched.count(patch_asar.INJECT_1), 1)
        self.assertIn("St().catch(()=>{}),", patched)
        self.assertNotIn("qe().catch(()=>{}),", patched)


if __name__ == "__main__":
    unittest.main(verbosity=2)
