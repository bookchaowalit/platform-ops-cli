#!/usr/bin/env python3
"""Verify the five core repositories against local owning suites and record their revisions."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import stat
import subprocess
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from core_quality_suites import offline_environment, run_suite

OPS_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_REPORT = OPS_ROOT / ".runtime/quality/core-latest.json"


@dataclass(frozen=True)
class Repository:
    folder: str
    override: str
    depends_on: tuple[str, ...] = ()


REPOSITORIES = {
    "solo-ops": Repository("platform-ops-cli", "SOLO_OPS_ROOT", ("solo-mcp", "empire-platform")),
    "solo-mcp": Repository("platform-mcp-aggregator", "SOLO_MCP_ROOT", ("solo-ops",)),
    "empire-platform": Repository("platform-empire", "SOLO_PLATFORM_ROOT", ("solo-ops",)),
    "solo-cell-kit": Repository("platform-cellkit", "SOLO_CELL_KIT_ROOT"),
    "solo-web": Repository("life-dashboard-web", "SOLO_WEB_ROOT"),
}


def git(root: Path, *args: str) -> bytes:
    return subprocess.check_output(
        ["git", "-c", "core.fsmonitor=false", "--no-optional-locks", "-C", str(root), *args],
        stderr=subprocess.DEVNULL, timeout=30,
    )


def repository_roots() -> dict[str, Path]:
    ops = Path(os.environ.get("SOLO_OPS_ROOT") or OPS_ROOT).expanduser().resolve()
    try:
        common_git = Path(os.fsdecode(git(ops, "rev-parse", "--path-format=absolute", "--git-common-dir").strip()))
        siblings = common_git.parent.parent
    except (OSError, subprocess.SubprocessError):
        siblings = ops.parent
    return {
        target: Path(os.environ.get(repo.override) or (ops if target == "solo-ops" else siblings / repo.folder))
        .expanduser().resolve()
        for target, repo in REPOSITORIES.items()
    }


def checkout_snapshot(root: Path) -> dict | None:
    """Hash tracked and non-ignored source, with modes and symlinks bound to their paths."""
    try:
        actual = Path(os.fsdecode(git(root, "rev-parse", "--show-toplevel").strip())).resolve()
        if actual != root:
            return None
        head = git(root, "rev-parse", "HEAD").decode("ascii").strip()
        state = git(root, "status", "--porcelain", "-z", "--untracked-files=all")
        names = git(root, "ls-files", "-z", "--cached", "--others", "--exclude-standard").split(b"\0")
        digest = hashlib.sha256()
        digest.update(head.encode("ascii") + b"\0")
        digest.update(hashlib.sha256(state).digest())
        for name in sorted(set(names) - {b""}):
            path = root / os.fsdecode(name)
            digest.update(name + b"\0")
            try:
                mode = path.lstat().st_mode
            except FileNotFoundError:
                digest.update(b"missing\0")
                continue
            digest.update(str(mode).encode("ascii") + b"\0")
            if stat.S_ISLNK(mode):
                digest.update(hashlib.sha256(os.fsencode(os.readlink(path))).digest())
            elif stat.S_ISREG(mode):
                if path.resolve() != path:
                    return None
                with path.open("rb") as content:
                    digest.update(hashlib.file_digest(content, "sha256").digest())
            else:
                # A gitlink or special file needs its own checkout evidence.
                return None
        return {"head": head, "dirty": bool(state), "fingerprint": digest.hexdigest()}
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return None


def evaluate(
    selected: list[str], roots: dict[str, Path], require_clean: bool, timeout: int, scratch: Path,
) -> tuple[dict, dict]:
    required = {name for target in selected for name in (target, *REPOSITORIES[target].depends_on)}
    before = {name: checkout_snapshot(roots[name]) for name in sorted(required)}
    targets = {}
    for target in selected:
        blockers = []
        checks = []
        dependencies = REPOSITORIES[target].depends_on
        if before[target] is None:
            blockers.append("checkout_unavailable")
        if require_clean and before[target] and before[target]["dirty"]:
            blockers.append("dirty_checkout")
        for dependency in dependencies:
            if before[dependency] is None:
                blockers.append(f"dependency_unavailable:{dependency}")
            elif require_clean and before[dependency]["dirty"]:
                blockers.append(f"dirty_dependency:{dependency}")
        if not blockers:
            target_scratch = scratch / target
            target_scratch.mkdir()
            env = offline_environment(target_scratch, roots)
            checks = run_suite(target, roots[target], env, target_scratch, timeout)
        targets[target] = {"before": before[target], "checks": checks, "blockers": blockers}

    after = {name: checkout_snapshot(roots[name]) for name in sorted(required)}
    for target, result in targets.items():
        result["after"] = after[target]
        if before[target] != after[target]:
            result["blockers"].append("checkout_changed")
        for dependency in REPOSITORIES[target].depends_on:
            if before[dependency] != after[dependency]:
                result["blockers"].append(f"dependency_changed:{dependency}")
        passed = result["checks"] and all(check["status"] == "passed" for check in result["checks"])
        result["status"] = "passed" if not result["blockers"] and passed else "failed"
    dependencies = {
        name: {"before": before[name], "after": after[name]}
        for name in sorted(required.difference(selected))
    }
    return targets, dependencies


def write_report(path: Path, report: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as output:
        temp = Path(output.name)
        json.dump(report, output, indent=2)
        output.write("\n")
    try:
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--list", action="store_true", help="show available target IDs")
    parser.add_argument("--only", help="verify only the named comma-separated targets")
    parser.add_argument("--require-clean", action="store_true", help="block dirty checkouts")
    parser.add_argument("--timeout-seconds", type=int, default=600, help="deadline for each owning command")
    parser.add_argument("--output", type=Path, default=DEFAULT_REPORT)
    args = parser.parse_args(argv)
    if args.timeout_seconds < 1:
        parser.error("--timeout-seconds must be at least 1")
    if args.list:
        for target in REPOSITORIES:
            print(target)
        return 0
    selected = list(REPOSITORIES) if args.only is None else list(dict.fromkeys(part.strip() for part in args.only.split(",")))
    if any(target not in REPOSITORIES for target in selected):
        parser.error("--only must contain target IDs from --list")
    started = datetime.now(timezone.utc).isoformat()
    with tempfile.TemporaryDirectory(prefix="core-quality-") as scratch:
        targets, dependencies = evaluate(selected, repository_roots(), args.require_clean, args.timeout_seconds, Path(scratch))
    passed = all(result["status"] == "passed" for result in targets.values())
    subset = args.only is not None
    report = {
        "schema_version": 1,
        "scope": "core-subset" if subset else "core-local",
        "status": ("partial" if subset else "passed") if passed else "failed",
        "full_core_gate": passed and not subset,
        "release_ready": False,
        "started_at": started,
        "completed_at": datetime.now(timezone.utc).isoformat(),
        "require_clean": args.require_clean,
        "targets": targets,
        "dependencies": dependencies,
        "unverified": ["hosted_oidc", "production_smoke", "business_uat", "products_outside_core"],
    }
    write_report(args.output.expanduser(), report)
    for target, result in targets.items():
        failures = [f"{check['check']}={check['error']}" for check in result["checks"] if check["status"] != "passed"]
        detail = ", ".join([*result["blockers"], *failures])
        print(f"{result['status'].upper():7} {target}" + (f" ({detail})" if detail else ""))
    print(f"Core verification {report['status']}. Evidence written to {args.output}")
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
