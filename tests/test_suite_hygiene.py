"""The normal test suite must not leave files in the folder it is run from.

Regression for 0.4.60: three NotificationTests ran main() with the relative
config path "test.toml", so main()'s real per-TOML lock created
test.toml.lock in the current working directory (often the project folder).
"""

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]

# Every normal test module that runs app.main() or the Syncerate CLI.
MAIN_CALLING_MODULES = (
    "tests.test_app_and_logging",
    "tests.test_broken_pipe_continuation",
    "tests.test_dataset_validation_reporting",
    "tests.test_live_app_integration",
    "tests.test_locking",
    "tests.test_notifications",
    "tests.test_review_regressions",
    "tests.test_sandbox_findings",
)


class SuiteHygieneTests(unittest.TestCase):
    def test_main_calling_tests_leave_working_directory_untouched(self):
        with tempfile.TemporaryDirectory() as td:
            env = dict(os.environ)
            env["PYTHONPATH"] = str(PROJECT_ROOT) + (
                os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else ""
            )
            result = subprocess.run(
                [sys.executable, "-B", "-m", "unittest", *MAIN_CALLING_MODULES],
                cwd=td, env=env, stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=600,
            )
            output = result.stdout.decode("utf-8", "replace")
            self.assertEqual(result.returncode, 0, output[-3000:])
            self.assertEqual(sorted(os.listdir(td)), [], "tests left files in the working directory")


if __name__ == "__main__":
    unittest.main()
