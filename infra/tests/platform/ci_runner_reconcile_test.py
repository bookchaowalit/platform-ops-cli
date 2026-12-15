#!/usr/bin/env python3
"""Label detection, missing-runner naming and run.sh up's container swap for local/reconcile.py (no GitHub, no host)."""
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


def job(runs_on: str) -> str:
    return f"on: push\njobs:\n  a:\n    runs-on: {runs_on}\n    steps:\n      - run: echo\n"


class ForInstanceTest(unittest.TestCase):
    def test_only_file_limits_one_instance(self) -> None:
        specs = ["a=https://github.com/o/a", "b=https://github.com/o/b", "c=https://github.com/org-c"]
        with tempfile.TemporaryDirectory() as d:
            Path(d, "runners-2-only.txt").write_text("# busy ones\na c  # org\n")
            one, two = {"instance": ""}, {"instance": "2"}
            self.assertEqual(reconcile.for_instance(one, specs, Path(d)), specs)
            self.assertEqual(reconcile.for_instance(two, specs, Path(d)), [specs[0], specs[2]])

    def test_checked_in_list_names_manifest_runners(self) -> None:
        names = {s.split("=", 1)[0] for s in (LOCAL / "runners.txt").read_text().split() if "=" in s}
        self.assertLessEqual(reconcile.only_names({"instance": "2"}), names)


class AsksForRunnerTest(unittest.TestCase):
    def test_runs_on_forms(self) -> None:
        for value in ("[self-hosted, linux, x64, railway]", "[self-hosted, local]",
                      "\n      - self-hosted\n      - railway",
                      "[self-hosted,\n      linux, railway]",
                      "\n      labels: [self-hosted, railway]",
                      "\n      group: homelab\n      labels: local",
                      "[self-hosted, Railway]"):
            with self.subTest(value=value):
                self.assertTrue(reconcile.asks_for_runner(job(value)))
        self.assertTrue(reconcile.asks_for_runner(
            'jobs:\n  a:\n    "runs-on": [self-hosted, railway]\n'))

    def test_reusable_workflow_runner_input(self) -> None:
        text = ("jobs:\n  ci:\n    uses: o/r/.github/workflows/ci.yml@abc\n    with:\n"
                "      runner: '[\"self-hosted\",\"linux\",\"x64\",\"railway\"]'\n")
        self.assertTrue(reconcile.asks_for_runner(text))

    def test_other_runners_and_text_do_not_count(self) -> None:
        for text in (
            job("ubuntu-latest"),
            job("[self-hosted, docker]"),
            job("${{ inputs.local }}"),
            "jobs:\n  a:\n    runs-on: ubuntu-latest\n    steps:\n      - run: |\n          runs-on: local\n",
            "jobs:\n  a:\n    runs-on: ubuntu-latest\n    env:\n      TARGET: railway\n",
            "# runs-on: [self-hosted, railway]\njobs: {}\n",
            "not: [valid",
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

    def test_new_names_are_valid_unique_and_never_reuse_a_saved_or_slot_name(self) -> None:
        asking = [repo("bookchaowalit/New_Repo.Web"), repo("bookchaowalit-x/sales-crm"),
                  repo("bookchaowalit/old-app"), repo("bookchaowalit/slot2")]
        added = reconcile.missing(asking, self.RUNNERS, used={"old-app"})
        self.assertEqual(added, [("new-repo-web", "https://github.com/bookchaowalit/New_Repo.Web"),
                                 ("sales-crm-2", "https://github.com/bookchaowalit-x/sales-crm"),
                                 ("old-app-2", "https://github.com/bookchaowalit/old-app"),
                                 ("slot2-2", "https://github.com/bookchaowalit/slot2")])
        long = reconcile.missing([repo("bookchaowalit/" + "x" * 90)], self.RUNNERS)
        self.assertLessEqual(len("local2-" + long[0][0] + "-99"), 64)
        for name, _ in added:
            self.assertRegex(name, reconcile.SPEC_NAME)

    def test_entries_no_longer_owner_only_are_found_then_commented_out(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "runners.txt"
            path.write_text("# note\nmine=https://github.com/bookchaowalit/mine "
                            "shared=https://github.com/BookChaowalit/shared\n"
                            "gone=https://github.com/bookchaowalit/gone\n")
            os.environ["CI_RUNNER_EXTRA_MANIFEST"] = str(path)
            original = reconcile.owner_only
            reconcile.owner_only = {"bookchaowalit/mine": True, "BookChaowalit/shared": False}.get
            try:
                self.assertEqual(reconcile.no_longer_owner_only(),
                                 ["shared (BookChaowalit/shared)", "gone (bookchaowalit/gone)"])
                self.assertNotIn("# suspended", path.read_text())  # finding them changes nothing
                self.assertEqual(len(reconcile.take_off_shared(True)), 2)
                self.assertEqual(reconcile._specs(path), ["mine=https://github.com/bookchaowalit/mine"])
                self.assertEqual(path.read_text().count("# suspended "), 2)
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            finally:
                reconcile.owner_only = original
                del os.environ["CI_RUNNER_EXTRA_MANIFEST"]

    def test_append_starts_a_new_line(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "runners.txt"
            path.write_text("a=https://github.com/bookchaowalit/a")
            os.environ["CI_RUNNER_EXTRA_MANIFEST"] = str(path)
            try:
                reconcile.append_additions([("b", "https://github.com/bookchaowalit/b")])
            finally:
                del os.environ["CI_RUNNER_EXTRA_MANIFEST"]
            lines = path.read_text().splitlines()
            self.assertEqual(lines[0], "a=https://github.com/bookchaowalit/a")
            self.assertTrue(lines[1].startswith("# "))
            self.assertEqual(lines[2], "b=https://github.com/bookchaowalit/b")


class LeftoverTest(unittest.TestCase):
    """A cut-off update is reported, never swapped back by the automatic run."""

    def _found(self, stdout: str, code: int = 0) -> str | None:
        real = reconcile.subprocess.run
        reconcile.subprocess.run = lambda *a, **k: subprocess.CompletedProcess(a, code, stdout, "")
        try:
            return reconcile.leftover({"container": "c", "host": "h"})
        finally:
            reconcile.subprocess.run = real

    def test_reports_previous_paused_and_unreadable(self) -> None:
        self.assertIn("c.previous", self._found("previous\n"))
        self.assertIn("docker unpause c", self._found("paused\n"))
        self.assertIn("cannot be read", self._found("unreadable\n"))
        self.assertIn("cannot be read", self._found("", code=255))  # ssh failed
        self.assertIsNone(self._found("none\n"))


class RunUpTest(unittest.TestCase):
    """run.sh up: idle wait, pause before the last look, and putting the old container back."""

    def run_up(self, busy: bool = False, run_status: int = 0, restarts: int = 0, just_took: bool = False, log_lines: str = "", inspect_error: bool = False,
               extra: dict | None = None, previous: bool = False, locked: bool = False) -> tuple[subprocess.CompletedProcess[str], list[str]]:
        with tempfile.TemporaryDirectory() as tmp:
            scratch = Path(tmp)
            calls = scratch / "calls"
            bin_dir = scratch / "bin"
            bin_dir.mkdir()
            # The saved-registration listing names every runner, so no token is needed.
            names = " ".join(s.split("=", 1)[0] for s in reconcile.load_manifest()[0].split())
            worker = "Runner.Worker spawnclient" if busy else ""
            log_text = log_lines or ("Running job: build" if just_took else "")
            # A small stateful docker: tracks whether ci-runner-local exists (renames, rm, run).
            (bin_dir / "docker").write_text(f"""#!/usr/bin/env python3
import os, sys
args = sys.argv[1:]
with open({str(calls)!r}, "a") as f:
    f.write(" ".join(args) + "\\n")
mark = {str(scratch / "exists")!r}
exists = lambda: os.path.exists(mark)
def put(flag):
    if flag: open(mark, "w").close()
    elif exists(): os.remove(mark)
prev = mark + ".previous"
def put_prev(flag):
    if flag: open(prev, "w").close()
    elif os.path.exists(prev): os.remove(prev)
if not os.path.exists(mark + ".init"):
    open(mark + ".init", "w").close(); put(True); put_prev({previous})
verb = args[0]
if verb == "create" and {locked}:
    print("Conflict. The container name is already in use", file=sys.stderr); sys.exit(1)
if verb == "inspect" and {inspect_error}:
    print("error during connect: ssh: connection reset", file=sys.stderr); sys.exit(1)
if verb == "inspect":
    name = args[-1]
    if (name == "ci-runner-local" and not exists()) or (
            name == "ci-runner-local.previous" and not os.path.exists(prev)):
        print("Error: No such container: " + name, file=sys.stderr); sys.exit(1)
    print("true false {restarts}" if "RestartCount" in " ".join(args) else "true")
elif verb == "logs":
    print({log_text!r})
elif verb == "top":
    print("PID ARGS\\n1 /bin/bash multi-runner\\n2 Runner.Listener run\\n{worker}")
elif verb == "run":
    joined = " ".join(args)
    if "--entrypoint" in joined:
        print("\\n".join({names!r}.split()))
    elif "REGISTER_ONLY" not in joined:
        if {run_status}: sys.exit({run_status})
        put(True)
elif verb == "rename":
    if args[1] == "ci-runner-local": put(False)
    if args[1] == "ci-runner-local.previous": put_prev(False)
    if args[2] == "ci-runner-local": put(True)
    if args[2] == "ci-runner-local.previous": put_prev(True)
elif verb == "rm" and args[-1] == "ci-runner-local":
    put(False)
elif verb == "rm" and args[-1] == "ci-runner-local.previous":
    put_prev(False)
""")
            (bin_dir / "docker").chmod(0o755)
            env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}",
                   "CI_RUNNER_STATE": str(scratch / "state"), "CI_RUNNER_IDLE_WAIT": "0",
                   "CI_RUNNER_START_CHECK": "0",
                   "DOCKER_HOST": "unix:///nonexistent/runner-test.sock",
                   "XDG_CONFIG_HOME": str(scratch / "config"), **(extra or {})}
            env.pop("CI_RUNNER_EXTRA_MANIFEST", None)
            result = subprocess.run(["bash", str(LOCAL / "run.sh"), "up"], env=env, text=True,
                                    capture_output=True, timeout=30, check=False)
            lines = calls.read_text().splitlines() if calls.exists() else []
            # The lock is checked on its own (test_lock_*); the other tests look at the rest.
            self.lock_calls = [c for c in lines if ".lock" in c]
            return result, [c for c in lines if ".lock" not in c]

    def test_lock_is_taken_and_released(self) -> None:
        result, _ = self.run_up()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([c.split()[0] for c in self.lock_calls], ["create", "rm"])

    def test_lock_held_elsewhere_stops_up(self) -> None:
        result, calls = self.run_up(locked=True)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("holds ci-runner-local.lock", result.stderr)
        self.assertFalse([c for c in calls if c.split()[0] in ("pause", "rename", "stop", "rm", "run")])
        self.assertEqual([c.split()[0] for c in self.lock_calls], ["create"])  # not removed: not ours

    def test_a_left_previous_stops_before_anything_changes(self) -> None:
        result, calls = self.run_up(previous=True)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("previous exists", result.stderr)
        self.assertFalse([c for c in calls if c.split()[0] in ("pause", "rename", "stop", "rm", "run")])

    def test_a_failed_precheck_stops_before_registering(self) -> None:
        result, calls = self.run_up(extra={"CI_RUNNER_PRECHECK": "exit 1"})
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("pre-check failed", result.stderr)
        self.assertFalse([c for c in calls if c.split()[0] in ("pause", "rename", "stop") or "REGISTER_ONLY" in c])

    def test_busy_container_is_left_alone(self) -> None:
        old_done_new_taken = ("2026-12-14 03:01:22Z: Job old / a (.) completed with result: Succeeded\n"
                              "2026-12-14 03:01:26Z: Running job: new / b (.)")
        quick_job = ("2026-12-14 03:01:26Z: Running job: build / b (.)\n"
                     "2026-12-14 03:01:40Z: Job build / b (.) completed with result: Succeeded")
        for kwargs in ({"busy": True}, {"just_took": True}, {"log_lines": old_done_new_taken},
                       {"log_lines": quick_job}):
            with self.subTest(**kwargs):
                result, calls = self.run_up(**kwargs)
                self.assertEqual(result.returncode, 75, result.stderr)
                self.assertFalse([c for c in calls if c.split()[0] in ("stop", "rename", "rm")])
                verbs = [c.split()[0] for c in calls]
                self.assertNotIn("pause", verbs)
                self.assertEqual(verbs[-1], "unpause")  # the exit trap: never left paused

    def test_a_finished_job_without_a_new_one_is_idle(self) -> None:
        result, calls = self.run_up(log_lines="2026-12-14 03:02:56Z: Job build / b (.) completed with result: Succeeded")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("rm ci-runner-local.previous", calls)

    def test_idle_container_is_paused_then_replaced(self) -> None:
        result, calls = self.run_up()
        self.assertEqual(result.returncode, 0, result.stderr)
        verbs = [c.split()[0] for c in calls]
        self.assertLess(verbs.index("pause"), verbs.index("stop"))
        self.assertIn("rename ci-runner-local ci-runner-local.previous", calls)
        self.assertEqual(calls[-1], "rm ci-runner-local.previous")

    def test_failed_start_puts_the_old_container_back(self) -> None:
        result, calls = self.run_up(run_status=1)
        self.assertEqual(result.returncode, 1)
        self.assertIn("previous container is back", result.stderr)
        self.assertLess(calls.index("start ci-runner-local.previous"),
                        calls.index("rename ci-runner-local.previous ci-runner-local"))

    def test_unreadable_docker_changes_nothing(self) -> None:
        result, calls = self.run_up(inspect_error=True)
        self.assertEqual(result.returncode, 1)
        self.assertIn("cannot read the container state", result.stderr)
        self.assertFalse([c for c in calls if c.split()[0] in ("stop", "rename", "rm", "pause")])

    def test_restarted_new_container_is_kept_and_the_run_fails(self) -> None:
        result, calls = self.run_up(restarts=2)
        self.assertEqual(result.returncode, 1)
        self.assertIn("restarted; kept", result.stderr)
        self.assertNotIn("rename ci-runner-local.previous ci-runner-local", calls)
        self.assertNotIn("rm -f ci-runner-local", calls)


if __name__ == "__main__":
    unittest.main()
