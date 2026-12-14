#!/usr/bin/env python3
"""Give every private repository that asks for the homelab runners a runner on both instances.

A repository "asks" when a workflow on its default branch or on an open pull request's head names the
`railway` or `local` label in `runs-on:` or in a reusable workflow's `runner:` input. One that no entry
of local/runners.txt or of the private additions file covers (its own entry or its organization's) is
appended to the additions file (${XDG_CONFIG_HOME:-~/.config}/platform-ops-cli/ci-runner/runners.txt,
see README "Add a repository to the homelab runners"). Then every instance whose running container has
other RUNNERS than the manifest gets `run.sh up`, with that container's own memory, CPU, tmpfs,
state folder and SELinux settings, and CI_RUNNER_IDLE_WAIT, so it is replaced only while no job runs.

    reconcile.py                 dry run: what would be added and which instances would be updated
    reconcile.py --apply         do it (the Mac mini's launchd job runs this every 30 minutes)
    reconcile.py --install-schedule   install that launchd job (macOS)

Only repositories of the owner's account and of `bookchaowalit-*` organizations are considered.
Registration tokens come from run.sh (local gh login) and are never printed.
"""
from __future__ import annotations

import argparse
import base64
import datetime as dt
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
OWNER = "bookchaowalit"
LABELS = ("railway", "local")
# Instance "" (names local-<name>) and "2" (local2-<name>); host = SSH alias of the Docker host.
INSTANCES = (
    {"instance": "", "host": "fedora", "container": "ci-runner-local"},
    {"instance": "2", "host": "ci-s14", "container": "ci-runner-local-2"},
)
IDLE_WAIT = 1800
SPEC_NAME = re.compile(r"^[a-z0-9][a-z0-9-]*$")
LABEL_TOKEN = re.compile(r"(?<![\w.$-])(%s)(?![\w-])" % "|".join(LABELS))
KEY_LINE = re.compile(r"^(\s*)(?:-\s+)?(runs-on|runner)\s*:\s*(.*)$")
LAUNCH_LABEL = "com.bookchaowalit.ci-runner-reconcile"
CHECKOUT = Path.home() / ".local/share/bookchaowalit/platform-ops-cli"
REPO_URL = "https://github.com/bookchaowalit/platform-ops-cli.git"


def log(message: str) -> None:
    print(f"{dt.datetime.now().strftime('%Y-%m-%d %H:%M:%S')} {message}", flush=True)


def gh_json(path: str) -> object:
    """GET a GitHub API path with the local gh login; None on 404."""
    result = subprocess.run(["gh", "api", path], capture_output=True, text=True, timeout=60)
    if result.returncode != 0:
        if "HTTP 404" in result.stderr:
            return None
        raise RuntimeError(f"gh api {path.split('?')[0]} failed: {result.stderr.strip()[:200]}")
    return json.loads(result.stdout)


def gh_pages(path: str) -> list:
    out = subprocess.run(["gh", "api", "--paginate", path], capture_output=True, text=True,
                         timeout=300, check=True).stdout
    items: list = []
    for chunk in re.split(r"(?<=\])\s*(?=\[)", out.strip()):
        if chunk:
            items.extend(json.loads(chunk))
    return items


def asks_for_runner(text: str) -> bool:
    """True when a runs-on or runner value (inline, or a block list under it) names a homelab label."""
    lines = text.splitlines()
    for i, line in enumerate(lines):
        if line.lstrip().startswith("#"):
            continue
        match = KEY_LINE.match(line)
        if not match:
            continue
        indent, value = len(match.group(1)), match.group(3).split(" #")[0]
        if LABEL_TOKEN.search(value):
            return True
        if value.strip() in ("", "|", ">", "|-", ">-"):
            for follow in lines[i + 1:]:
                if not follow.strip() or follow.lstrip().startswith("#"):
                    continue
                if len(follow) - len(follow.lstrip()) <= indent and not follow.lstrip().startswith("-"):
                    break
                if LABEL_TOKEN.search(follow.split(" #")[0]):
                    return True
    return False


def workflow_texts(repo: str, ref: str, cache: dict) -> list[str]:
    listing = gh_json(f"repos/{repo}/contents/.github/workflows?ref={ref}")
    texts = []
    for item in listing if isinstance(listing, list) else []:
        if item.get("type") != "file" or not item["name"].endswith((".yml", ".yaml")):
            continue
        if item["sha"] not in cache:
            blob = gh_json(f"repos/{repo}/git/blobs/{item['sha']}")
            cache[item["sha"]] = base64.b64decode(blob["content"]).decode("utf-8", "replace") if blob else ""
        texts.append(cache[item["sha"]])
    return texts


def candidate_repos() -> list[dict]:
    repos = gh_pages("user/repos?visibility=private&affiliation=owner,organization_member&per_page=100")
    keep = []
    for repo in repos:
        owner = repo["owner"]["login"]
        if repo.get("archived") or not repo.get("private"):
            continue
        if owner != OWNER and not owner.startswith(f"{OWNER}-"):
            continue  # never another organization's repositories
        keep.append(repo)
    return sorted(keep, key=lambda r: r["full_name"].lower())


def repos_asking(repos: list[dict]) -> list[dict]:
    cache: dict = {}
    asking = []
    for repo in repos:
        name = repo["full_name"]
        refs = [repo["default_branch"]]
        for pull in gh_pages(f"repos/{name}/pulls?state=open&per_page=100"):
            if (pull.get("head", {}).get("repo") or {}).get("full_name") == name:
                refs.append(pull["head"]["sha"])
        if any(asks_for_runner(t) for ref in refs for t in workflow_texts(name, ref, cache)):
            asking.append(repo)
    return asking


def load_manifest() -> tuple[str, int]:
    """RUNNERS of runners.txt plus the private additions, and the image's slot count (run.sh's loader)."""
    script = ('source "$1/runner-manifest.sh"; load_runner_manifest "$1/runners.txt" || exit 1; '
              'printf "%s\\n%s\\n" "$RUNNER_SLOTS" "$RUNNERS"')
    result = subprocess.run(["bash", "-c", script, "_", str(HERE)], capture_output=True, text=True,
                            timeout=30)
    if result.returncode != 0:
        raise RuntimeError(f"runner manifest: {result.stderr.strip()}")
    slots, runners = result.stdout.split("\n", 1)
    return runners.strip(), int(slots)


def extra_manifest() -> Path:
    if os.environ.get("CI_RUNNER_EXTRA_MANIFEST"):
        return Path(os.environ["CI_RUNNER_EXTRA_MANIFEST"])
    config = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return config / "platform-ops-cli/ci-runner/runners.txt"


def missing(asking: list[dict], runners: str) -> list[tuple[str, str]]:
    specs = [s.split("=", 1) for s in runners.split()]
    covered = {url.lower() for _, url in specs}
    names = {name for name, _ in specs}
    additions = []
    for repo in asking:
        url = repo["html_url"]
        org_url = url.rsplit("/", 1)[0]
        if url.lower() in covered or org_url.lower() in covered:
            continue
        base = re.sub(r"[^a-z0-9-]+", "-", repo["name"].lower()).strip("-") or "repo"
        name, n = base, 2
        while name in names:
            name, n = f"{base}-{n}", n + 1
        names.add(name)
        additions.append((name, url))
    return additions


def append_additions(additions: list[tuple[str, str]]) -> None:
    path = extra_manifest()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    stamp = dt.date.today().isoformat()
    with path.open("a") as handle:
        handle.write(f"# {stamp}: added by local/reconcile.py (workflows ask for the homelab runners)\n")
        for name, url in additions:
            handle.write(f"{name}={url}\n")
    path.chmod(0o600)


def container_settings(inst: dict) -> dict | None:
    """The running container's RUNNERS and resource settings; None if it is not running there."""
    fmt = "{{json .State.Running}}\t{{json .Config.Env}}\t{{json .HostConfig}}\t{{json .Mounts}}"
    result = subprocess.run(["ssh", "-o", "BatchMode=yes", inst["host"], "docker", "inspect",
                             "--format", f"'{fmt}'", inst["container"]],
                            capture_output=True, text=True, timeout=60)
    if result.returncode != 0:
        return None
    running, env, host, mounts = (json.loads(part) for part in result.stdout.strip().split("\t"))
    if not running:
        return None
    # Only RUNNERS is read from the environment; nothing else from it is kept or printed.
    runners = next((e.split("=", 1)[1] for e in env if e.startswith("RUNNERS=")), "")
    config = next((m for m in mounts if m.get("Destination") == "/runner-config"), None)
    if config is None:
        raise RuntimeError(f"{inst['container']} on {inst['host']}: no /runner-config mount")
    bind = next((b for b in host.get("Binds") or [] if b.split(":")[1:2] == ["/runner-config"]), "")
    tmpfs = (host.get("Tmpfs") or {}).get("/_work", "")
    size = re.search(r"size=([0-9]+[kmg]?)", tmpfs)
    return {
        "runners": runners,
        "state": str(Path(config["Source"]).parent),
        "memory": f"{host['Memory'] // 2**20}m" if host.get("Memory") else "",
        "cpus": f"{host['NanoCpus'] / 1e9:g}" if host.get("NanoCpus") else "",
        "tmpfs": size.group(1) if size else "",
        "selinux": "1" if re.search(r":[^:]*[zZ][^:]*$", bind) else "",
    }


def update_instance(inst: dict, settings: dict) -> int:
    env = {**os.environ, "DOCKER_HOST": f"ssh://{inst['host']}", "CI_RUNNER_STATE": settings["state"],
           "CI_RUNNER_IDLE_WAIT": str(IDLE_WAIT)}
    env.pop("CI_RUNNER_INSTANCE", None)
    if inst["instance"]:
        env["CI_RUNNER_INSTANCE"] = inst["instance"]
    for key, var in (("memory", "CI_RUNNER_MEMORY"), ("cpus", "CI_RUNNER_CPUS"),
                     ("tmpfs", "CI_RUNNER_WORK_TMPFS"), ("selinux", "CI_RUNNER_SELINUX")):
        env.pop(var, None)
        if settings[key]:
            env[var] = settings[key]
    result = subprocess.run(["bash", str(HERE / "run.sh"), "up"], env=env, capture_output=True,
                            text=True, timeout=IDLE_WAIT + 3600)
    for line in (result.stdout + result.stderr).splitlines()[-5:]:
        log(f"  {inst['container']}: {line}")
    return result.returncode


def check_online(runners: str, inst: dict, names: list[str]) -> list[str]:
    prefix = f"local{inst['instance']}-"
    urls = dict(s.split("=", 1) for s in runners.split())
    offline = []
    for name in names:
        path = urls[name].removeprefix("https://github.com/")
        api = f"repos/{path}" if "/" in path else f"orgs/{path}"
        data = gh_json(f"{api}/actions/runners?per_page=100") or {}
        if not any(r["name"] == prefix + name and r["status"] == "online" for r in data.get("runners", [])):
            offline.append(prefix + name)
    return offline


def reconcile(apply: bool) -> int:
    if shutil.which("bash") is None or subprocess.run(
            ["bash", "-c", "((BASH_VERSINFO[0] >= 4))"]).returncode != 0:
        raise RuntimeError("needs bash 4 or newer first on PATH (macOS: brew install bash)")
    runners, slots = load_manifest()
    asking = repos_asking(candidate_repos())
    log(f"{len(asking)} private repositories ask for the homelab runners")
    additions = missing(asking, runners)
    if additions:
        total = len(runners.split()) + len(additions)
        if total > slots:
            raise RuntimeError(f"{total} runners would exceed the image's {slots} slots (raise "
                               "ARG RUNNER_SLOTS in the Dockerfile)")
        for name, url in additions:
            log(f"{'add' if apply else 'would add'} {name}={url}")
        if apply:
            append_additions(additions)
            runners, _ = load_manifest()
    status = 0
    for inst in INSTANCES:
        settings = container_settings(inst)
        if settings is None:
            log(f"{inst['container']} is not running on {inst['host']}: skipped")
            status = 1
            continue
        current = settings["runners"].split()
        wanted = runners.split() if apply else runners.split() + [f"{n}={u}" for n, u in additions]
        # Order does not matter (registrations are kept by name), so only a changed set restarts.
        if set(current) == set(wanted):
            log(f"{inst['container']} on {inst['host']}: up to date ({len(current)} runners)")
            continue
        new = [s.split("=", 1)[0] for s in wanted if s not in current]
        gone = [s.split("=", 1)[0] for s in current if s not in wanted]
        log(f"{inst['container']} on {inst['host']}: {'updating' if apply else 'would update'}"
            f" (new: {' '.join(new) or '-'}; removed: {' '.join(gone) or '-'})")
        if not apply:
            continue
        code = update_instance(inst, settings)
        if code == 75:
            log(f"{inst['container']}: busy, will retry on the next run")
            continue
        if code != 0:
            log(f"{inst['container']}: run.sh up failed ({code})")
            status = 1
            continue
        offline = check_online(runners, inst, new)
        if offline:
            log(f"{inst['container']}: not online yet: {' '.join(offline)}")
    return status


def install_schedule() -> None:
    python = sys.executable
    wrapper = (
        f'set -eu; d="{CHECKOUT}"; '
        f'[ -d "$d/.git" ] || git clone -q --depth 1 {REPO_URL} "$d"; '
        'git -C "$d" fetch -q --depth 1 origin main; git -C "$d" checkout -q --detach FETCH_HEAD; '
        f'exec "{python}" "$d/infra/ci-runner/local/reconcile.py" --apply'
    )
    logfile = Path.home() / "Library/Logs/ci-runner-reconcile.log"
    plist = f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
	<key>EnvironmentVariables</key>
	<dict>
		<key>PATH</key>
		<string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin</string>
	</dict>
	<key>Label</key>
	<string>{LAUNCH_LABEL}</string>
	<key>LowPriorityIO</key>
	<true/>
	<key>Nice</key>
	<integer>10</integer>
	<key>ProgramArguments</key>
	<array>
		<string>/bin/bash</string>
		<string>-c</string>
		<string>{wrapper.replace('&', '&amp;').replace('<', '&lt;')}</string>
	</array>
	<key>RunAtLoad</key>
	<false/>
	<key>StandardErrorPath</key>
	<string>{logfile}</string>
	<key>StandardOutPath</key>
	<string>{logfile}</string>
	<key>StartInterval</key>
	<integer>1800</integer>
</dict>
</plist>
"""
    target = Path.home() / f"Library/LaunchAgents/{LAUNCH_LABEL}.plist"
    target.write_text(plist)
    uid = os.getuid()
    subprocess.run(["launchctl", "bootout", f"gui/{uid}/{LAUNCH_LABEL}"], capture_output=True)
    subprocess.run(["launchctl", "bootstrap", f"gui/{uid}", str(target)], check=True)
    print(f"installed {target} (every 30 min, log {logfile})")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--apply", action="store_true", help="add missing runners and update instances")
    parser.add_argument("--install-schedule", action="store_true", help="install the macOS launchd job")
    args = parser.parse_args()
    if args.install_schedule:
        install_schedule()
        return 0
    if os.environ.get("CI_RUNNER_RECONCILE") == "off":
        log("CI_RUNNER_RECONCILE=off: nothing done")
        return 0
    try:
        return reconcile(args.apply)
    except (RuntimeError, subprocess.SubprocessError) as error:
        log(f"error: {error}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
