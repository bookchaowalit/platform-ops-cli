#!/usr/bin/env python3
"""Exercise the Ops test runner against isolated test scripts."""

from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from textwrap import dedent
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import run_all  # noqa: E402


class ScriptRunnerTest(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def script(self, name: str, source: str) -> None:
        (self.root / f"{name}_test.py").write_text(dedent(source), encoding="utf-8")

    def run_suite(self, *options: str) -> tuple[int, dict]:
        argv = ["run_all.py", "--json", *options]
        with patch.object(run_all, "TESTS", self.root), patch.object(run_all, "INFRA", self.root), \
                patch.object(sys, "argv", argv), contextlib.redirect_stdout(io.StringIO()) as output:
            code = run_all.main()
        return code, json.loads(output.getvalue())

    def test_strict_suite_reports_execution_without_raw_logs(self) -> None:
        self.script("assertion", """
            assert 2 + 2 == 4
            print("arbitrary script output")
            print("Assertions passed")
        """)
        self.script("unittest", """
            import unittest
            class Arithmetic(unittest.TestCase):
                def test_add(self):
                    self.assertEqual(2 + 2, 4)
            unittest.main()
        """)
        code, result = self.run_suite("--strict")
        self.assertEqual(code, 0, result)
        self.assertEqual(result["status"], "passed")
        self.assertEqual([row["status"] for row in result["scripts"]], ["passed", "passed"])
        self.assertEqual(result["scripts"][0]["assertions"], 1)
        self.assertEqual(result["scripts"][1]["unittest_cases"], 1)
        self.assertNotIn("arbitrary script output", json.dumps(result))

    def test_strict_rejects_script_and_unittest_skips(self) -> None:
        self.script("missing_script_fixture", 'print("SKIP: fixture absent")')
        self.script("missing_unittest_fixture", """
            import unittest
            class Fixture(unittest.TestCase):
                @unittest.skip("fixture absent")
                def test_requires_fixture(self):
                    pass
                def test_without_fixture(self):
                    self.assertTrue(True)
            unittest.main()
        """)
        code, result = self.run_suite("--strict")
        self.assertEqual(code, 1, result)
        self.assertEqual(result["status"], "partial")
        self.assertEqual([row["status"] for row in result["scripts"]], ["skipped", "skipped"])
        self.assertEqual(result["scripts"][1]["skipped_cases"], ["__main__.Fixture.test_requires_fixture"])
        self.assertEqual(self.run_suite()[0], 0)

    def test_empty_script_unreachable_assertion_and_empty_unittest_fail(self) -> None:
        self.script("empty", "# intentionally empty")
        self.script("printed_count", 'print("Results: 1 passed, 0 failed")')
        self.script("silent_assertion", "assert True")
        self.script("unreachable", '''
            if False: assert True
            print("Assertions passed")
        ''')
        self.script("unittest_empty", "import unittest\nunittest.main()")
        code, result = self.run_suite("--strict")
        self.assertEqual(code, 1, result)
        self.assertEqual(result["status"], "failed")
        self.assertTrue(all(row["status"] == "empty" for row in result["scripts"]))

    def test_discovery_cannot_stand_in_for_strict_execution(self) -> None:
        self.script("alpha", 'assert True\nprint("Assertions passed")')
        self.assertEqual(self.run_suite("--list")[1]["status"], "listed")
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as exit:
            self.run_suite("--strict", "--list")
        self.assertEqual(exit.exception.code, 2)

    def test_strict_rejects_filtered_and_empty_discovery(self) -> None:
        self.script("alpha", 'assert True\nprint("Assertions passed")')
        self.script("beta", 'assert True\nprint("Assertions passed")')
        code, result = self.run_suite("--strict", "--only", "alpha")
        self.assertEqual(code, 1, result)
        self.assertEqual(result["status"], "partial")
        self.assertEqual((result["selected"], result["discovered"]), (1, 2))
        self.assertEqual(self.run_suite("--only", "alpha")[0], 0)
        code, result = self.run_suite("--only", "no-such-test")
        self.assertEqual(code, 1, result)
        self.assertEqual(result["status"], "failed")

    def test_preserves_failure_without_copying_output_to_json(self) -> None:
        self.script("failure", 'print("arbitrary failure detail")\nraise SystemExit(3)')
        code, result = self.run_suite("--strict")
        self.assertEqual(code, 1, result)
        self.assertEqual(result["scripts"][0]["exit_code"], 3)
        self.assertEqual(result["scripts"][0]["status"], "failed")
        self.assertNotIn("arbitrary failure detail", json.dumps(result))

    @unittest.skipUnless(os.name == "posix", "requires POSIX process groups")
    def test_timeout_kills_child_process_in_script_group(self) -> None:
        marker = self.root / "child-survived"
        child_code = f"import time; from pathlib import Path; time.sleep(2); Path({str(marker)!r}).touch()"
        self.script("timeout", f"""
            import subprocess
            import sys
            import time
            subprocess.Popen([sys.executable, "-c", {child_code!r}])
            time.sleep(10)
        """)
        code, result = self.run_suite("--strict", "--timeout", "1")
        self.assertEqual(code, 1, result)
        self.assertEqual(result["scripts"][0]["status"], "timeout")
        time.sleep(1.1)
        self.assertFalse(marker.exists())


if __name__ == "__main__":
    unittest.main()
