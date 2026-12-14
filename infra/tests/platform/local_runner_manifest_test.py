#!/usr/bin/env python3
"""Exercise the local runner entry points with no host or GitHub access."""
from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path


LOCAL = Path(__file__).resolve().parents[2] / "ci-runner" / "local"


class LocalRunnerManifestTest(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.scratch = Path(temporary.name)
        mock_bin = self.scratch / "bin"
        mock_bin.mkdir()
        self.contact = self.scratch / "host-contact"
        self.arguments = self.scratch / "host-arguments"
        for command in ("docker", "podman", "gh", "ssh", "infisical"):
            stub = mock_bin / command
            stub.write_text(
                '#!/bin/sh\nprintf "%s\\n" "$0" >> "$RUNNER_TEST_CONTACT"\n'
                'printf "%s\\n" "$*" >> "$RUNNER_TEST_ARGUMENTS"\n'
                'exit "${RUNNER_TEST_COMMAND_STATUS:-97}"\n'
            )
            stub.chmod(0o755)
        self.env = {
            **os.environ,
            "PATH": f"{mock_bin}:{os.environ['PATH']}",
            "XDG_CONFIG_HOME": str(self.scratch / "config"),
            "CI_RUNNER_STATE": str(self.scratch / "state"),
            "DOCKER_HOST": "unix:///nonexistent/runner-test.sock",
            "RUNNER_TEST_CONTACT": str(self.contact),
            "RUNNER_TEST_ARGUMENTS": str(self.arguments),
            "RUNNER_TEST_COMMAND_STATUS": "97",
        }
        self.env.pop("CI_RUNNER_EXTRA_MANIFEST", None)

    def run_script(self, script: str, action: str = "plan") -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", str(LOCAL / script), action], env=self.env,
            text=True, capture_output=True, timeout=10, check=False,
        )

    def test_plan_works_without_a_private_manifest_and_makes_no_external_calls(self) -> None:
        for script, source in (("run.sh", "runners.txt"), ("run-docker.sh", "runners-docker.txt")):
            with self.subTest(script=script):
                baseline = sum(
                    len(line.split()) for line in (LOCAL / source).read_text().splitlines()
                    if line.strip() and not line.lstrip().startswith("#")
                )
                result = self.run_script(script)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(f"base={baseline} extra=0 total={baseline}", result.stdout)
        self.assertFalse(self.contact.exists())

    def test_plan_adds_private_repositories_from_default_and_explicit_files(self) -> None:
        default = Path(self.env["XDG_CONFIG_HOME"]) / "platform-ops-cli" / "ci-runner"
        default.mkdir(parents=True)
        (default / "runners.txt").write_bytes(
            b"  # personal targets\r\n"
            b"fixture-alpha=https://github.com/example/fixture-alpha\r\n"
            b"fixture-beta=https://github.com/example/fixture-beta\r\n"
        )
        local = self.run_script("run.sh")
        self.assertEqual(local.returncode, 0, local.stderr)
        self.assertIn("extra=2", local.stdout)
        self.assertNotIn("example/fixture", local.stdout)
        defaults_docker = self.run_script("run-docker.sh")
        self.assertEqual(defaults_docker.returncode, 0, defaults_docker.stderr)
        self.assertIn("extra=0", defaults_docker.stdout)

        alternate = self.scratch / "docker private.txt"
        alternate.write_text("fixture-scan=https://github.com/example/fixture-alpha\n")
        self.env["CI_RUNNER_EXTRA_MANIFEST"] = str(alternate)
        docker = self.run_script("run-docker.sh")
        self.assertEqual(docker.returncode, 0, docker.stderr)
        self.assertIn("extra=1", docker.stdout)
        self.assertNotIn("fixture-alpha", docker.stdout)
        self.assertFalse(self.contact.exists())

    def test_bad_private_input_blocks_up_before_any_external_calls(self) -> None:
        manifest = self.scratch / "extra.txt"
        self.env["CI_RUNNER_EXTRA_MANIFEST"] = str(manifest)
        for script, source in (("run.sh", "runners.txt"), ("run-docker.sh", "runners-docker.txt")):
            baseline_alias = next(
                line.split("=", 1)[0].strip() for line in (LOCAL / source).read_text().splitlines()
                if line.strip() and not line.lstrip().startswith("#")
            )
            for text in (
                None,
                "fixture-org=https://github.com/example\n",
                "fixture-injection=https://github.com/example/fixture;\n",
                "fixture-traverse=https://github.com/example/..\n",
                f"{baseline_alias}=https://github.com/example/fixture\n",
                "fixture=https://github.com/example/one\nfixture=https://github.com/example/two\n",
            ):
                with self.subTest(script=script, text=text):
                    if text is None:
                        manifest.unlink(missing_ok=True)
                    else:
                        manifest.write_text(text)
                    result = self.run_script(script, "up")
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("private manifest", result.stderr)
        self.assertFalse(self.contact.exists())

    def test_plan_and_up_reject_more_runners_than_the_image_can_hold(self) -> None:
        manifest = self.scratch / "too-many.txt"
        manifest.write_text("".join(
            f"fixture-{number}=https://github.com/example/fixture-{number}\n"
            for number in range(40)
        ))
        self.env["CI_RUNNER_EXTRA_MANIFEST"] = str(manifest)
        for script in ("run.sh", "run-docker.sh"):
            for action in ("plan", "up"):
                with self.subTest(script=script, action=action):
                    result = self.run_script(script, action)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("default image capacity", result.stderr)
        self.assertFalse(self.contact.exists())

    def test_invalid_manifest_does_not_prevent_stopping_existing_runners(self) -> None:
        self.env["CI_RUNNER_EXTRA_MANIFEST"] = str(self.scratch / "missing.txt")
        for script in ("run.sh", "run-docker.sh"):
            with self.subTest(script=script):
                result = self.run_script(script, "down")
                self.assertEqual(result.returncode, 97, result.stderr)
        # run.sh calls docker more than once (the up/down lock, then stop); each tool in order.
        self.assertEqual(
            list(dict.fromkeys(Path(line).name for line in self.contact.read_text().splitlines())),
            ["docker", "ssh"],
        )

    def test_status_checks_the_extra_repo_with_the_existing_inventory(self) -> None:
        manifest = self.scratch / "private.txt"
        manifest.write_text("fixture=https://github.com/example/private-repo\n")
        self.env.update({
            "CI_RUNNER_EXTRA_MANIFEST": str(manifest),
            "RUNNER_TEST_COMMAND_STATUS": "0",
            "INFISICAL_PROJECT_ID": "offline-test",
        })
        for script, source in (("run.sh", "runners.txt"), ("run-docker.sh", "runners-docker.txt")):
            with self.subTest(script=script):
                self.arguments.unlink(missing_ok=True)
                baseline = (LOCAL / source).read_text().splitlines()
                count = sum(
                    len(line.split()) for line in baseline
                    if line.strip() and not line.lstrip().startswith("#")
                )
                result = self.run_script(script, "status")
                self.assertEqual(result.returncode, 0, result.stderr)
                queries = [
                    line for line in self.arguments.read_text().splitlines()
                    if "/actions/runners" in line
                ]
                self.assertEqual(len(queries), count + 1)
                self.assertIn("repos/example/private-repo/actions/runners", queries[-1])


if __name__ == "__main__":
    unittest.main()
