#!/usr/bin/env python3
"""Bring apps that vendor a shared design-floor theme up to its latest version, one pull request each.

  design_floor_sync.py --root ROOT               report what would change (default)
  design_floor_sync.py --root ROOT --open-prs    push a branch and open the pull request

An app takes part by vendoring the file (see design-floor/README.md). Every clone under ROOT is read
at origin/HEAD, and the change is made in a temporary worktree, so nobody's working tree is touched.
A copy that was edited in place is reported, never overwritten. A version whose pull request already
exists, open or closed, is left alone. Exits 1 when an app needs a person or a step failed.
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import os
import re
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import design_floor_drift as drift

# The shared CSS. The base tokens and mappings are left out (a new version of those only adds names), and so are
# the React parts of the shells: they import each other, and this tool opens one pull request per file.
DEFAULT_THEMES = [
    "preset-saas", "ui", "pattern-document", "aliases-shells", "shell-workspace", "shell-app",
    "shell-reader", "shell-dashboard",
]
NO_REMOTE = "no remote"
LOCK = Path(tempfile.gettempdir()) / f"design-floor-sync-{os.getuid()}.lock"
TITLE = "design: shared theme "


def run(*args: str, cwd: Path | None = None) -> str:
    try:
        done = subprocess.run(args, cwd=cwd, capture_output=True, encoding="utf-8", errors="replace", timeout=180)
    except subprocess.TimeoutExpired as error:
        raise RuntimeError(f"{' '.join(args[:3])}: no answer in {error.timeout:.0f} s") from error
    if done.returncode:
        raise RuntimeError(f"{' '.join(args[:3])}: {(done.stderr or done.stdout).strip()[:300]}")
    return done.stdout


def clones(root: Path) -> list[Path]:
    """Main checkouts under root; a linked worktree has a .git file and is not one."""
    found = []
    for dirpath, dirnames, _ in os.walk(root):
        if ".git" in dirnames:
            found.append(Path(dirpath))
            dirnames[:] = []
        else:
            dirnames[:] = [d for d in dirnames if d not in drift.SKIP_DIRS]
    return sorted(found)


def fetch(repo: Path) -> str | None:
    """Bring origin up to date: None when done, else what went wrong (NO_REMOTE: nothing to sync)."""
    try:
        if not run("git", "remote", cwd=repo).split():
            return NO_REMOTE
        run("git", "fetch", "-q", "origin", cwd=repo)
        run("git", "remote", "set-head", "origin", "--auto", cwd=repo)  # follows a renamed default branch
    except (RuntimeError, OSError, subprocess.SubprocessError) as error:
        return str(error)
    return None


def reference(name: str) -> tuple[Path, dict]:
    for rel in drift.REFERENCE_FILES:
        info = drift.parse(drift.FLOOR / rel)
        if info and info["name"] == name:
            return drift.FLOOR / rel, info
    raise SystemExit(f"no design-floor file is named {name}")


def vendored(repo: Path, commit: str, name: str) -> list[str]:
    done = subprocess.run(
        ["git", "-c", "core.quotePath=false", "grep", "-lzE", f"^/\\* design-floor {name} [0-9]", commit, "--", "*.css", "*.tsx"],
        cwd=repo, capture_output=True, encoding="utf-8", errors="replace", timeout=60,
    )
    if done.returncode > 1:
        raise RuntimeError(done.stderr.strip()[:300])
    paths = [line.split(":", 1)[1] for line in done.stdout.split("\0")[:-1]]
    # The floor's own source holds the reference, not a copy of it.
    return [p for p in paths if "design-floor/fixtures/" not in p and not p.startswith(f"architecture/{drift.FLOOR.name}/")]


def slug(repo: Path) -> str:
    """owner/name of origin, so gh never falls back to another remote."""
    url = run("git", "remote", "get-url", "origin", cwd=repo).strip().removesuffix(".git")
    return "/".join(url.replace(":", "/").split("/")[-2:])


def pull_requests(repo: Path, branch: str) -> list[str]:
    return run("gh", "pr", "list", "-R", slug(repo), "--head", branch, "--state", "all", "--json", "url,isCrossRepository", "--jq", ".[]|select(.isCrossRepository|not)|.url", cwd=repo).split()


def waiting(repo: Path, name: str) -> list[str]:
    """Open pull requests for any version of this theme: a second one would conflict with the first."""
    rows = run("gh", "pr", "list", "-R", slug(repo), "--state", "open", "--limit", "200", "--json", "url,headRefName,isCrossRepository",
               "--jq", '.[]|select(.isCrossRepository|not)|.headRefName+" "+.url', cwd=repo).splitlines()
    return [row.split()[1] for row in rows if re.match(rf"design-floor/{re.escape(name)}-\d", row)]


def leftover(repo: Path, branch: str, name: str, css: str) -> str:
    """The tip of a branch that a run pushed without getting its pull request: one commit on the default branch
    that only brings vendored copies up to date, so it can be rebuilt. Empty when there is no such branch, or
    when it holds anything else: then the push below fails instead of overwriting someone's work."""
    if not run("git", "ls-remote", "--heads", "origin", f"refs/heads/{branch}", cwd=repo):
        return ""
    run("git", "fetch", "-q", "origin", f"refs/heads/{branch}", cwd=repo)
    tip, *parents = run("git", "rev-list", "--parents", "-n", "1", "FETCH_HEAD", cwd=repo).split()
    if len(parents) != 1 or run("git", "merge-base", parents[0], "origin/HEAD", cwd=repo).strip() != parents[0]:
        return ""
    if not run("git", "log", "-1", "--format=%s", tip, cwd=repo).startswith(TITLE):
        return ""
    releases = drift.load_releases()
    rows = run("git", "-c", "core.quotePath=false", "diff", "--raw", "--no-renames", parents[0], tip, cwd=repo).split("\n")[:-1]
    same = bool(rows)
    for row in rows:
        (old_mode, new_mode, _, _, status), path = row[1:].split("\t")[0].split(), row.split("\t", 1)[1]
        if status != "M" or old_mode != new_mode or run("git", "show", f"{tip}:{path}", cwd=repo) != css:
            return ""
        before = drift.parse_text(run("git", "show", f"{parents[0]}:{path}", cwd=repo))
        if not before or before["name"] != name or drift.classify(before, releases) in ("edited", "unknown"):  # this tool never replaces those
            return ""
    return tip if same else ""


def push(repo: Path, commit: str, branch: str, title: str, paths: list[str], source: Path, replaces: str) -> None:
    # The commit that was checked, not a newer origin/HEAD, so an edit made since shows up as a conflict. The
    # lease lets the push replace only that exact tip, or with none only create the branch.
    with tempfile.TemporaryDirectory(prefix="design-floor-sync-") as temp:
        tree = Path(temp) / "tree"
        run("git", "worktree", "add", "--detach", str(tree), commit, cwd=repo)
        try:
            for path in paths:
                (tree / path).write_bytes(source.read_bytes())
            run("git", "add", "--", *paths, cwd=tree)
            run("git", "commit", "-m", title, cwd=tree)
            run("git", "push", f"--force-with-lease=refs/heads/{branch}:{replaces}", "origin", f"HEAD:refs/heads/{branch}", cwd=tree)
        finally:
            run("git", "worktree", "remove", "--force", str(tree), cwd=repo)


def update(repo: Path, commit: str, name: str, paths: list[str], old: str, open_prs: bool) -> str:
    source, latest = reference(name)
    branch = f"design-floor/{name}-{latest['version']}"
    if existing := pull_requests(repo, branch):
        return f"already has {existing[0]}"
    if older := waiting(repo, name):
        return f"waits for {older[0]} to be merged or closed"
    if not open_prs:
        return "would open a pull request"
    base = run("git", "symbolic-ref", "--short", "refs/remotes/origin/HEAD", cwd=repo).strip().split("/", 1)[1]
    title = f"{TITLE}{name} {old} -> {latest['version']}"
    push(repo, commit, branch, title, paths, source, leftover(repo, branch, name, source.read_text(encoding="utf-8")))
    body = (
        f"Updates the vendored shared theme `{name}` from {old} to {latest['version']}, unchanged from its reference "
        "(`platform-ops-cli`, `architecture/design-floor`; see its CHANGELOG.md).\n\n"
        "The look of shared parts changes on purpose: neutrals, status colours, radius or control size. "
        "Values in `app-theme.css` still win. Close this pull request to skip this version."
    )
    try:
        return "opened " + run("gh", "pr", "create", "-R", slug(repo), "--head", branch, "--base", base, "--title", title, "--body", body, cwd=repo).strip()
    except RuntimeError:
        if existing := pull_requests(repo, branch):  # it was made after all, or by another run
            return f"already has {existing[0]}"
        raise  # the branch stays; the next run rebuilds it


@contextlib.contextmanager
def only_run():
    """One run that opens pull requests at a time on this machine; a second one could rebuild the first one's branch."""
    with open(LOCK, "w") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit("another design-floor sync is running; try again when it is done") from None
        yield


def sync(root: Path, names: list[str], open_prs: bool) -> int:
    with only_run() if open_prs else contextlib.nullcontext():
        return scan(root, names, open_prs)


def scan(root: Path, names: list[str], open_prs: bool) -> int:
    if drift.check():
        return 1
    if not root.is_dir():
        print(f"  FAIL: {root} is not a folder")
        return 1
    for name in names:
        reference(name)  # a mistyped name stops here
    releases = drift.load_releases()
    problems = users = 0
    repos = clones(root)
    with ThreadPoolExecutor(max_workers=8) as pool:
        fetched = list(pool.map(fetch, repos))
    for repo, failure in zip(repos, fetched, strict=True):
        if failure == NO_REMOTE:
            continue
        try:
            if failure:
                raise RuntimeError(failure)
            commit = run("git", "rev-parse", "origin/HEAD", cwd=repo).strip()
            for name in names:
                paths = vendored(repo, commit, name)
                if not paths:
                    continue
                users += 1
                behind, versions, before = [], set(), problems
                for path in paths:
                    info = drift.parse_text(run("git", "show", f"{commit}:{path}", cwd=repo))
                    status = drift.classify(info, releases) if info else "unknown"
                    if status in ("edited", "unknown"):
                        print(f"  FAIL: {repo.name} {path} is {status}; fix it by hand")
                        problems += 1
                    elif status != "current":
                        behind.append(path)
                        versions.add(info["version"])
                if problems > before:  # a pull request for half the copies would hide the rest from later runs
                    continue
                if not behind:
                    print(f"  {repo.name}: {name} nothing to update")
                    continue
                old = min(versions, key=drift.semver)
                latest = reference(name)[1]["version"]
                result = update(repo, commit, name, behind, old, open_prs)
                print(f"  {repo.name}: {name} {old} -> {latest}: {result}")
        except (RuntimeError, OSError, subprocess.TimeoutExpired) as error:
            print(f"  FAIL: {repo.name}: {error}")
            problems += 1
    print(f"{users} app(s) use {', '.join(names)}; {problems} problem(s)")
    return 1 if problems else 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--name", action="append", help=f"design-floor file to sync (default {DEFAULT_THEMES[0]})")
    parser.add_argument("--open-prs", action="store_true")
    args = parser.parse_args()
    return sync(args.root, args.name or DEFAULT_THEMES, args.open_prs)


if __name__ == "__main__":
    sys.exit(main())
