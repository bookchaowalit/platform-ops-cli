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
        for patch in (
            mock.patch.object(drift, "FLOOR", floor),
            mock.patch.object(drift, "RELEASES", floor / "releases.json"),
            mock.patch.object(drift, "REFERENCE_FILES", ["presets/saas.css"]),
            mock.patch.object(sync, "run", self.run_without_github),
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
        branch = args[args.index("--head") + 1]
        if args[2] == "create":
            self.prs[f"{cwd.name}:{branch}"] = "https://example.test/pr/1"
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

    def test_a_branch_left_without_a_pull_request_gets_one(self):
        """The branch is rebuilt, so a copy added since the failed run is in it too."""
        self.app("behind", self.old)
        self.sync()
        self.prs.clear()
        origin = self.root / "origins/behind"
        (origin / "second.css").write_text(self.old)
        git("add", ".", cwd=origin)
        git("commit", "-qm", "second", cwd=origin)
        code, out = self.sync()
        self.assertEqual((code, len(self.prs)), (0, 1), out)
        self.assertEqual(git("show", "design-floor/preset-saas-1.1.0:second.css", cwd=origin), self.new)

    def test_a_branch_moved_by_someone_else_is_not_overwritten(self):
        self.app("behind", self.old)
        origin, branch = self.root / "origins/behind", "design-floor/preset-saas-1.1.0"
        lookup = sync.pull_requests

        def someone_pushes_meanwhile(repo, name):
            git("branch", branch, "main", cwd=origin)
            return lookup(repo, name)

        with mock.patch.object(sync, "pull_requests", someone_pushes_meanwhile):
            code, out = self.sync()
        self.assertEqual((code, self.prs), (1, {}), out)
        self.assertEqual(git("rev-parse", branch, cwd=origin), git("rev-parse", "main", cwd=origin))

    def test_follows_a_renamed_default_branch_and_thai_paths(self):
        self.app("behind", None)
        origin = self.root / "origins/behind"
        git("branch", "-m", "trunk", cwd=origin)
        (origin / "แอป").mkdir()
        (origin / "แอป/saas.css").write_text(self.old)
        git("add", ".", cwd=origin)
        git("commit", "-qm", "x", cwd=origin)
        code, out = self.sync()
        self.assertEqual((code, len(self.prs)), (0, 1), out)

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
