"""薄入口的真实进程兼容测试。"""

from __future__ import annotations

import subprocess
import sys
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent


class EntrypointTest(unittest.TestCase):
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


if __name__ == "__main__":
    unittest.main(verbosity=2)
