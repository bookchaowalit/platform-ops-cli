#!/usr/bin/env python3
"""Label detection, missing-runner naming and run.sh's idle wait for local/reconcile.py (no GitHub, no host)."""
from __future__ import annotations

import importlib.util
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

LOCAL = Path(__file__).resolve().parents[2] / "ci-runner" / "local"
SPEC = importlib.util.spec_from_file_location("reconcile", LOCAL / "reconcile.py")
reconcile = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(reconcile)


def repo(full_name: str) -> dict:
    return {"full_name": full_name, "name": full_name.split("/")[1],
            "html_url": f"https://github.com/{full_name}"}


class AsksForRunnerTest(unittest.TestCase):
    def test_inline_runs_on_and_reusable_runner_input(self) -> None:
        self.assertTrue(reconcile.asks_for_runner("jobs:\n  a:\n    runs-on: [self-hosted, linux, x64, railway]\n"))
        self.assertTrue(reconcile.asks_for_runner("    with:\n      runner: '[\"self-hosted\",\"linux\",\"x64\",\"railway\"]'\n"))
        self.assertTrue(reconcile.asks_for_runner("    runs-on: [self-hosted, local]\n"))

    def test_block_list(self) -> None:
        text = "    runs-on:\n      - self-hosted\n      - railway\n    steps:\n"
        self.assertTrue(reconcile.asks_for_runner(text))

    def test_hosted_runners_comments_and_lookalikes_do_not_count(self) -> None:
        for text in (
            "    runs-on: ubuntu-latest\n",
            "    # runs-on: [self-hosted, railway]\n",
            "    runs-on: ubuntu-latest # not railway\n",
            "    runs-on: ${{ inputs.local }}\n",
            "    runs-on: [self-hosted, docker]\n",
            "    runs-on:\n      - ubuntu-latest\n    env:\n      TARGET: railway\n",
            "    env:\n      DEPLOY: railway\n",
        ):
            with self.subTest(text=text):
                self.assertFalse(reconcile.asks_for_runner(text))


class MissingTest(unittest.TestCase):
    RUNNERS = ("sales-crm=https://github.com/bookchaowalit/sales-crm "
               "org-ai=https://github.com/bookchaowalit-ai")

    def test_repo_and_org_entries_cover(self) -> None:
        asking = [repo("bookchaowalit/sales-crm"), repo("bookchaowalit-ai/meeting-minutes"),
                  repo("bookchaowalit/Sales-CRM")]
        self.assertEqual(reconcile.missing(asking, self.RUNNERS), [])

    def test_new_names_are_valid_and_unique(self) -> None:
        asking = [repo("bookchaowalit/New_Repo.Web"), repo("bookchaowalit-x/sales-crm")]
        added = reconcile.missing(asking, self.RUNNERS)
        self.assertEqual(added, [("new-repo-web", "https://github.com/bookchaowalit/New_Repo.Web"),
                                 ("sales-crm-2", "https://github.com/bookchaowalit-x/sales-crm")])
        for name, _ in added:
            self.assertRegex(name, reconcile.SPEC_NAME)


class IdleWaitTest(unittest.TestCase):
    """run.sh up with CI_RUNNER_IDLE_WAIT: exit 75 while a job runs, never removing the container."""

    def run_up(self, busy: bool) -> tuple[subprocess.CompletedProcess[str], str]:
        with tempfile.TemporaryDirectory() as tmp:
            scratch = Path(tmp)
            calls = scratch / "calls"
            bin_dir = scratch / "bin"
            bin_dir.mkdir()
            # docker stub: build/run succeed, the saved-registration listing names every runner (so no
            # token is needed), exec (pgrep) reports a running job when busy.
            names = " ".join(s.split("=", 1)[0] for s in reconcile.load_manifest()[0].split())
            (bin_dir / "docker").write_text(
                "#!/bin/sh\n"
                f'echo "$*" >> "{calls}"\n'
                'case "$1" in\n'
                f'  exec) exit {0 if busy else 1} ;;\n'
                f'  run) case "$*" in *--entrypoint*) for n in {names}; do echo "$n"; done ;; esac ;;\n'
                "esac\nexit 0\n")
            (bin_dir / "docker").chmod(0o755)
            env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}",
                   "CI_RUNNER_STATE": str(scratch / "state"), "CI_RUNNER_IDLE_WAIT": "0",
                   "DOCKER_HOST": "unix:///nonexistent/runner-test.sock",
                   "XDG_CONFIG_HOME": str(scratch / "config")}
            env.pop("CI_RUNNER_EXTRA_MANIFEST", None)
            result = subprocess.run(["bash", str(LOCAL / "run.sh"), "up"], env=env, text=True,
                                    capture_output=True, timeout=30, check=False)
            return result, calls.read_text() if calls.exists() else ""

    def test_busy_container_is_not_replaced(self) -> None:
        result, calls = self.run_up(busy=True)
        self.assertEqual(result.returncode, 75, result.stderr)
        self.assertNotIn("rm -f", calls)

    def test_idle_container_is_replaced(self) -> None:
        result, calls = self.run_up(busy=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("rm -f ci-runner-local", calls)


if __name__ == "__main__":
    unittest.main()
