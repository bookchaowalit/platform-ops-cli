#!/usr/bin/env python3
"""Shared-theme sync: finds apps behind, opens one pull request each, never overwrites an edited copy."""

from __future__ import annotations

import contextlib
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import design_floor_drift as drift
import design_floor_sync as sync

REAL_RUN = sync.run
THEME = "app/design-floor/presets/saas.css"


def git(*args: str, cwd: Path) -> str:
    config = ["-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false"]
    return subprocess.run(["git", *config, *args], cwd=cwd, check=True, capture_output=True, text=True).stdout


class DesignFloorSyncTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        floor = self.root / "design-floor"
        (floor / "presets").mkdir(parents=True)
        self.old = self.theme("1.0.0", "#111111")
        self.new = self.theme("1.1.0", "#222222")
        (floor / "presets/saas.css").write_text(self.new)
        hashes = {v: drift.body_hash(t.split("\n", 1)[1]) for v, t in (("1.0.0", self.old), ("1.1.0", self.new))}
        (floor / "releases.json").write_text(json.dumps({"preset-saas": hashes}))
        self.prs: dict[str, str] = {}
        self.gh_fails = ""
        for patch in (
            mock.patch.object(drift, "FLOOR", floor),
            mock.patch.object(drift, "RELEASES", floor / "releases.json"),
            mock.patch.object(drift, "REFERENCE_FILES", ["presets/saas.css"]),
            mock.patch.object(sync, "run", self.run_without_github),
            mock.patch.object(sync, "LOCK", self.root / "lock"),
            mock.patch.dict("os.environ", {f"GIT_{who}_{what}": value for who in ("AUTHOR", "COMMITTER")
                                           for what, value in (("NAME", "t"), ("EMAIL", "t@example.com"))}),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    @staticmethod
    def theme(version: str, color: str) -> str:
        body = f":root {{ --color-bg: {color}; }}\n"
        return f"/* design-floor preset-saas {version} sha256:{drift.body_hash(body)} */\n{body}"

    def run_without_github(self, *args, cwd=None):
        if args[0] != "gh":
            return REAL_RUN(*args, cwd=cwd)
        self.assertEqual(args[args.index("-R") + 1], f"origins/{cwd.name}")
        if self.gh_fails == "down":
            raise RuntimeError("gh gave no answer")
        if "--head" not in args:
            return "".join(f"{key.split(':', 1)[1]} {url}\n" for key, url in self.prs.items() if key.startswith(f"{cwd.name}:"))
        branch = args[args.index("--head") + 1]
        if args[2] == "create":
            if self.gh_fails == "midway":
                self.gh_fails = "down"
                raise RuntimeError("gh gave no answer")
            if self.gh_fails != "before":
                self.prs[f"{cwd.name}:{branch}"] = "https://example.test/pr/1"
            if self.gh_fails:
                raise RuntimeError("gh gave no answer")
        return self.prs.get(f"{cwd.name}:{branch}", "")

    def app(self, name: str, css: str | None) -> Path:
        origin, clone = self.root / "origins" / name, self.root / "apps" / name
        origin.mkdir(parents=True)
        git("init", "-q", "-b", "main", cwd=origin)
        (origin / "README.md").write_text("x")
        if css:
            (origin / THEME).parent.mkdir(parents=True)
            (origin / THEME).write_text(css)
        git("add", ".", cwd=origin)
        git("commit", "-qm", "x", cwd=origin)
        clone.parent.mkdir(exist_ok=True)
        git("clone", "-q", str(origin), str(clone), cwd=self.root)
        return clone

    def sync(self, open_prs=True) -> tuple[int, str]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = sync.sync(self.root / "apps", ["preset-saas"], open_prs)
        return code, out.getvalue()

    def test_opens_one_pull_request_for_the_app_behind_and_leaves_its_checkout_alone(self):
        behind = self.app("behind", self.old)
        self.app("current", self.new)
        self.app("other", None)
        (behind / THEME).write_text("work in progress")
        code, out = self.sync()
        self.assertEqual(code, 0, out)
        self.assertEqual(list(self.prs), ["behind:design-floor/preset-saas-1.1.0"])
        self.assertEqual(git("show", f"design-floor/preset-saas-1.1.0:{THEME}", cwd=self.root / "origins/behind"), self.new)
        self.assertEqual((behind / THEME).read_text(), "work in progress")
        self.assertEqual(len(git("worktree", "list", cwd=behind).splitlines()), 1)
        self.assertIn("2 app(s) use preset-saas", out)
        self.assertIn("already has https://example.test/pr/1", self.sync()[1])

    def test_follows_a_renamed_default_branch_and_thai_paths(self):
        self.app("behind", None)
        origin = self.root / "origins/behind"
        git("branch", "-m", "trunk", cwd=origin)
        (origin / "แอป").mkdir()
        (origin / "แอป/saas.css").write_text(self.old)
        (origin / 'a "quoted".css').write_text(self.old)
        git("add", ".", cwd=origin)
        git("commit", "-qm", "x", cwd=origin)
        code, out = self.sync()
        self.assertEqual((code, len(self.prs)), (0, 1), out)

    def test_the_run_after_a_failed_pull_request_opens_it(self):
        self.app("behind", self.old)
        origin = self.root / "origins/behind"
        self.gh_fails = "before"
        code, out = self.sync()
        self.assertEqual((code, self.prs), (1, {}), out)
        (origin / "second.css").write_text(self.old)  # added since: the rebuilt branch has it too
        git("add", ".", cwd=origin)
        git("commit", "-qm", "second", cwd=origin)
        self.gh_fails = ""
        code, out = self.sync()
        self.assertEqual((code, len(self.prs)), (0, 1), out)
        self.assertEqual(git("show", "design-floor/preset-saas-1.1.0:second.css", cwd=origin), self.new)

    def test_goes_on_from_the_branch_of_a_run_that_lost_github(self):
        self.app("behind", self.old)
        origin = self.root / "origins/behind"
        self.gh_fails = "midway"
        self.assertEqual(self.sync()[0], 1)
        self.assertIn("design-floor/", git("branch", "--list", "design-floor/*", cwd=origin))
        self.gh_fails = ""
        code, out = self.sync()
        self.assertEqual((code, len(self.prs)), (0, 1), out)

    def test_a_leftover_branch_with_someones_commit_is_left_alone(self):
        self.app("behind", self.old)
        origin = self.root / "origins/behind"
        self.gh_fails = "midway"
        self.sync()
        self.gh_fails = ""
        git("checkout", "-q", "design-floor/preset-saas-1.1.0", cwd=origin)
        (origin / "README.md").write_text("fix")
        git("commit", "-qam", "fix", cwd=origin)
        tip = git("rev-parse", "HEAD", cwd=origin)
        git("checkout", "-q", "main", cwd=origin)
        code, out = self.sync()
        self.assertEqual((code, self.prs), (1, {}), out)
        self.assertEqual(git("rev-parse", "design-floor/preset-saas-1.1.0", cwd=origin), tip)

    def test_a_pull_request_made_without_an_answer_keeps_its_branch(self):
        self.app("behind", self.old)
        self.gh_fails = "after"
        code, out = self.sync()
        self.assertEqual((code, len(self.prs)), (0, 1), out)
        self.assertIn("design-floor/", git("branch", "--list", "design-floor/*", cwd=self.root / "origins/behind"))

    def test_waits_while_an_older_version_is_open(self):
        self.app("behind", self.old)
        self.prs["behind:design-floor/preset-saas-1.0.5"] = "https://example.test/pr/0"
        code, out = self.sync()
        self.assertEqual((code, len(self.prs)), (0, 1), out)
        self.assertIn("waits for https://example.test/pr/0", out)

    def test_a_copy_that_is_not_utf8_does_not_stop_the_others(self):
        self.app("a-latin", self.old)
        origin = self.root / "origins/a-latin"
        (origin / THEME).write_bytes(self.old.encode() + b"/* caf\xe9 */\n")
        git("commit", "-qam", "x", cwd=origin)
        self.app("behind", self.old)
        code, out = self.sync()
        self.assertEqual((code, list(self.prs)), (1, ["behind:design-floor/preset-saas-1.1.0"]), out)

    def test_a_branch_someone_made_is_not_overwritten(self):
        self.app("behind", self.old)
        origin, branch = self.root / "origins/behind", "design-floor/preset-saas-1.1.0"
        git("branch", branch, "main", cwd=origin)
        code, out = self.sync()
        self.assertEqual((code, self.prs), (1, {}), out)
        self.assertEqual(git("rev-parse", branch, cwd=origin), git("rev-parse", "main", cwd=origin))

    def test_goes_on_when_the_app_updated_one_copy_itself(self):
        self.app("behind", self.old)
        origin = self.root / "origins/behind"
        (origin / "second.css").write_text(self.old)
        git("add", ".", cwd=origin)
        git("commit", "-qm", "second", cwd=origin)
        self.gh_fails = "midway"
        self.sync()
        self.gh_fails = ""
        (origin / "second.css").write_text(self.new)
        git("commit", "-qam", "by hand", cwd=origin)
        code, out = self.sync()
        self.assertEqual((code, len(self.prs)), (0, 1), out)
        self.assertEqual(git("show", f"design-floor/preset-saas-1.1.0:{THEME}", cwd=origin), self.new)

    def test_a_broken_checkout_does_not_stop_the_others_and_one_without_a_remote_is_skipped(self):
        self.app("behind", self.old)
        (self.root / "apps/a-broken/.git").mkdir(parents=True)
        (self.root / "apps/local").mkdir()
        git("init", "-q", cwd=self.root / "apps/local")
        code, out = self.sync()
        self.assertEqual((code, len(self.prs)), (1, 1), out)
        self.assertIn("1 problem(s)", out)

    def test_a_manual_branch_that_replaces_an_edited_copy_is_left_alone(self):
        self.app("behind", self.old)
        origin, branch = self.root / "origins/behind", "design-floor/preset-saas-1.1.0"
        for subject in ("by hand", "design: shared theme by hand"):
            (origin / "own.css").write_text(self.old.replace("#111111", "#333333"))
            git("add", ".", cwd=origin)
            git("commit", "-qm", "own", "--allow-empty", cwd=origin)
            git("checkout", "-qB", branch, cwd=origin)
            (origin / "own.css").write_text(self.new)
            git("commit", "-qam", subject, cwd=origin)
            tip = git("rev-parse", "HEAD", cwd=origin)
            git("checkout", "-q", "main", cwd=origin)
            self.assertEqual((self.sync()[0], self.prs), (1, {}))
            self.assertEqual(git("rev-parse", branch, cwd=origin), tip)

    def test_waits_until_every_copy_in_the_app_can_be_updated(self):
        self.app("mixed", self.old)
        origin = self.root / "origins/mixed"
        (origin / "own.css").write_text(self.old.replace("#111111", "#333333"))
        git("add", ".", cwd=origin)
        git("commit", "-qm", "own", cwd=origin)
        self.assertEqual((self.sync()[0], self.prs), (1, {}))
        (origin / "own.css").write_text(self.old)
        git("commit", "-qam", "restored", cwd=origin)
        code, out = self.sync()
        self.assertEqual((code, len(self.prs)), (0, 1), out)
        self.assertEqual(git("show", "design-floor/preset-saas-1.1.0:own.css", cwd=origin), self.new)

    def test_only_one_run_opens_pull_requests_at_a_time(self):
        self.app("behind", self.old)
        with sync.only_run(), self.assertRaises(SystemExit):
            self.sync()
        self.assertEqual(self.prs, {})
        self.assertEqual(self.sync()[0], 0)

    def test_a_mistyped_name_stops(self):
        (self.root / "apps").mkdir()
        with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit):
            sync.sync(self.root / "apps", ["preset-sass"], False)

    def test_a_missing_root_is_a_failure(self):
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(sync.sync(self.root / "nowhere", ["preset-saas"], False), 1)

    def test_report_only_by_default(self):
        self.app("behind", self.old)
        code, out = self.sync(open_prs=False)
        self.assertEqual((code, self.prs), (0, {}))
        self.assertIn("1.0.0 -> 1.1.0: would open", out)

    def test_an_edited_copy_is_reported_not_overwritten(self):
        self.app("edited", self.old.replace("#111111", "#333333"))
        code, out = self.sync()
        self.assertEqual((code, self.prs), (1, {}))
        self.assertIn("is edited", out)


if __name__ == "__main__":
    unittest.main()
