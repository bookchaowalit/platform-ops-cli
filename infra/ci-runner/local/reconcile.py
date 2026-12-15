#!/usr/bin/env python3
"""Give every private repository that asks for the homelab runners a runner on both instances.

A repository "asks" when a workflow on its default branch, or on the head of an open pull request that the
owner opened from the same repository, names the `railway` or `local` label in a job's `runs-on` or in a
reusable workflow's `runner` input. One that no entry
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
import fcntl
import json
import os
import re
import shlex
import signal
import shutil
import subprocess
import sys
import time
import urllib.parse
from pathlib import Path
from xml.sax.saxutils import escape

import yaml

HERE = Path(__file__).resolve().parent
OWNER = "bookchaowalit"
LABELS = ("railway", "local")
# Instance "" (names local-<name>) and "2" (local2-<name>); host = SSH alias of the Docker host.
# CI_RUNNER_RECONCILE_VIA=tailscale (set by --install-schedule): the hosts over Tailscale. macOS gives a
# launchd job's Python no Local Network permission, so LAN addresses answer "No route to host" there.
_TS = os.environ.get("CI_RUNNER_RECONCILE_VIA") == "tailscale"
INSTANCES = (
    {"instance": "", "host": "fedora-ts" if _TS else "fedora", "container": "ci-runner-local"},
    {"instance": "2", "host": "ci-s14-ts" if _TS else "ci-s14", "container": "ci-runner-local-2"},
)
IDLE_WAIT = 1800
ONLINE_TRIES, ONLINE_PAUSE = 12, 15
PENDING = Path.home() / ".local/state/ci-runner-reconcile-verify.json"
SPEC_NAME = re.compile(r"^[a-z0-9][a-z0-9-]*$")
# multi-runner.sh links each runner name next to the image's /opt/runners/slot<N> folders.
RESERVED_NAME = re.compile(r"^slot[0-9]+$")
LOCK = Path.home() / ".local/state/ci-runner-reconcile.lock"
LAUNCH_LABEL = "com.bookchaowalit.ci-runner-reconcile"
CHECKOUT = Path.home() / ".local/share/bookchaowalit/platform-ops-cli"
REPO_URL = "https://github.com/bookchaowalit/platform-ops-cli.git"


def log(message: str) -> None:
    print(f"{dt.datetime.now().strftime('%Y-%m-%d %H:%M:%S')} {message}", flush=True)


def gh_json(path: str, timeout: float = 60) -> object:
    """GET a GitHub API path with the local gh login; None on 404."""
    result = subprocess.run(["gh", "api", path], capture_output=True, text=True, timeout=max(1, timeout))
    if result.returncode != 0:
        if "HTTP 404" in result.stderr:
            return None
        raise RuntimeError(f"gh api {path.split('?')[0]} failed: {result.stderr.strip()[:200]}")
    return json.loads(result.stdout)


def gh_pages(path: str) -> list:
    out = subprocess.run(["gh", "api", "--paginate", "--slurp", path], capture_output=True, text=True,
                         timeout=300, check=True).stdout
    return [item for page in json.loads(out) for item in page]


def _labels(value: object) -> list[str]:
    """Labels of a runs-on value or a reusable workflow's runner input (a JSON list as a string, too)."""
    if isinstance(value, str):
        text = value.strip()
        if text.startswith("["):
            try:
                value = json.loads(text)
            except ValueError:
                return []
        else:
            return [text]
    if isinstance(value, dict):
        return _labels(value.get("labels", []))
    return [v for v in value if isinstance(v, str)] if isinstance(value, list) else []


def asks_for_runner(text: str) -> bool:
    """True when a job's runs-on, or the runner input it passes to a reusable workflow, has a homelab label."""
    try:
        workflow = yaml.safe_load(text)
    except yaml.YAMLError:
        return False
    jobs = workflow.get("jobs") if isinstance(workflow, dict) else None
    for job in (jobs or {}).values() if isinstance(jobs, dict) else []:
        if not isinstance(job, dict):
            continue
        inputs = job.get("with") if isinstance(job.get("with"), dict) else {}
        for value in (job.get("runs-on"), inputs.get("runner")):
            # GitHub matches labels without regard to case.
            if any(label.strip().lower() in LABELS for label in _labels(value)):
                return True
    return False


def workflow_texts(repo: str, ref: str, cache: dict) -> list[str]:
    listing = gh_json(f"repos/{repo}/contents/.github/workflows?ref={urllib.parse.quote(ref, safe='')}")
    texts = []
    for item in listing if isinstance(listing, list) else []:
        if item.get("type") != "file" or not item["name"].endswith((".yml", ".yaml")):
            continue
        if item["sha"] not in cache:
            blob = gh_json(f"repos/{repo}/git/blobs/{item['sha']}")
            cache[item["sha"]] = base64.b64decode(blob["content"]).decode("utf-8", "replace") if blob else ""
        texts.append(cache[item["sha"]])
    return texts


def owner_only(full_name: str) -> bool | None:
    """True when the repository is private and nobody but the owner can push to it (no collaborators, no
    pending invitations, no deploy key that can write); None when it is gone (404). Any other API error stops the run."""
    repo = gh_json(f"repos/{full_name}")
    if repo is None:
        return None
    if not repo.get("private") or repo.get("archived"):
        return False
    people = gh_pages(f"repos/{full_name}/collaborators?affiliation=all&per_page=100")
    invites = gh_pages(f"repos/{full_name}/invitations?per_page=100")
    keys = gh_pages(f"repos/{full_name}/keys?per_page=100")  # a deploy key that can write is a pusher too
    return (not invites and all(p.get("login", "").lower() == OWNER for p in people)
            and all(k.get("read_only", False) for k in keys))


def candidate_repos(runners: str) -> list[dict]:
    """Private repositories of the owner's account, and of organizations that already have an org
    runner in the manifest (an organization is added by hand, with the PAT; see README)."""
    orgs = {url.rsplit("/", 1)[1].lower() for _, url in (s.split("=", 1) for s in runners.split())
            if url.count("/") == 3}
    repos = gh_pages("user/repos?visibility=private&affiliation=owner,organization_member&per_page=100")
    keep = []
    for repo in repos:
        owner = repo["owner"]["login"]
        if repo.get("archived") or not repo.get("private"):
            continue
        if owner != OWNER and owner.lower() not in orgs:
            continue  # never an organization the manifest does not already serve
        if owner == OWNER and owner_only(repo["full_name"]) is not True:
            continue  # shared with someone: their workflows could read every runner's registration
        keep.append(repo)
    return sorted(keep, key=lambda r: r["full_name"].lower())


def repos_asking(repos: list[dict]) -> list[dict]:
    cache: dict = {}
    asking = []
    for repo in repos:
        name = repo["full_name"]
        refs = [repo["default_branch"]]
        for pull in gh_pages(f"repos/{name}/pulls?state=open&per_page=100"):
            # Only the owner's own pull requests: a collaborator's branch must not open a shared runner.
            if ((pull.get("head", {}).get("repo") or {}).get("full_name") == name
                    and (pull.get("user") or {}).get("login") == OWNER):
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


def skipped() -> set[str]:
    """Repository URLs the owner keeps off the runners (skip.txt beside the additions file, one
    owner/name or URL a line), so removing an added entry is not undone by the next run."""
    path = extra_manifest().with_name("skip.txt")
    if not path.exists():
        return set()
    return {("https://github.com/" + line.strip().removeprefix("https://github.com/")).lower()
            for line in path.read_text().splitlines() if line.strip() and not line.lstrip().startswith("#")}


def missing(asking: list[dict], runners: str, used: set[str] = frozenset()) -> list[tuple[str, str]]:
    """Repositories no entry covers, each with a new runner name. `used` = names saved on the hosts:
    a saved registration is reused by name, so a name once used for another target is never given again."""
    specs = [s.split("=", 1) for s in runners.split()]
    covered = {url.lower() for _, url in specs}
    names = {name for name, _ in specs} | set(used)
    additions = []
    for repo in asking:
        url = repo["html_url"]
        org_url = url.rsplit("/", 1)[0]
        if url.lower() in covered or org_url.lower() in covered or url.lower() in skipped():
            continue
        # GitHub runner names are at most 64 characters: room for "local2-" and a "-<n>" suffix.
        base = re.sub(r"[^a-z0-9-]+", "-", repo["name"].lower())[:45].strip("-") or "repo"
        name, n = base, 2
        while name in names or RESERVED_NAME.match(name):
            name, n = f"{base}-{n}", n + 1
        names.add(name)
        additions.append((name, url))
    return additions


def append_additions(additions: list[tuple[str, str]]) -> None:
    path = extra_manifest()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    stamp = dt.date.today().isoformat()
    ends_open = path.exists() and path.stat().st_size and not path.read_bytes().endswith(b"\n")
    # Created owner-only from the start (os.open's mode applies to a new file).
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600), "a") as handle:
        if ends_open:
            handle.write("\n")
        handle.write(f"# {stamp}: added by local/reconcile.py (workflows ask for the homelab runners)\n")
        for name, url in additions:
            handle.write(f"{name}={url}\n")
    path.chmod(0o600)


def _specs(path: Path) -> list[str]:
    """name=url entries of a manifest file (parsed like runner-manifest.sh)."""
    if not path.exists():
        return []
    return [spec for line in path.read_text().splitlines() if not re.match(r"^\s*(#|$)", line)
            for spec in line.split()]


def not_owner_only(specs: list[str]) -> list[str]:
    """The entries among specs for a personal repository that GitHub confirms is no longer private and
    owner-only, or gone. A GitHub error raises (the run stops, nothing is changed)."""
    found = []
    for spec in specs:
        _, _, url = spec.partition("=")
        repo = url.removeprefix("https://github.com/")
        if "/" in repo and repo.split("/")[0].lower() == OWNER and owner_only(repo) is not True:
            found.append(spec)
    return found


def no_longer_owner_only(runners: str | None = None) -> list[str]:
    """Labels of the entries no longer owner-only: those of the additions file, or (given a RUNNERS
    list, as run.sh passes it just before registering) every entry of that list not in runners.txt."""
    if runners is None:
        specs = _specs(extra_manifest())
    else:
        shipped = set(_specs(HERE / "runners.txt"))
        specs = [spec for spec in runners.split() if spec not in shipped]
    return [f"{s.split('=', 1)[0]} ({s.split('=', 1)[1].removeprefix('https://github.com/')})"
            for s in not_owner_only(specs)]


def suspend(specs: list[str]) -> None:
    """Comment the entries out of the additions file (reversible: delete the comment prefix to put one
    back), so the next update takes their runners off. Written atomically, owner-only."""
    path = extra_manifest()
    stamp = dt.date.today().isoformat()
    out = []
    for line in path.read_text().splitlines():
        if re.match(r"^\s*(#|$)", line):
            out.append(line)
            continue
        kept = [spec for spec in line.split() if spec not in specs]
        out += [f"# suspended {stamp} (no longer private and owner-only): {spec}"
                for spec in line.split() if spec in specs]
        if kept:
            out.append(" ".join(kept))
    tmp = path.with_name(path.name + ".tmp")
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as handle:
        handle.write("\n".join(out) + "\n")
    os.replace(tmp, path)


def take_off_shared(apply: bool) -> list[str]:
    """Entries of the additions file no longer owner-only: taken off (apply) or named (dry run)."""
    bad = not_owner_only(_specs(extra_manifest()))
    if bad:
        names = ", ".join(s.split("=", 1)[0] for s in bad)
        if apply:
            suspend(bad)
            log(f"ACTION NEEDED: no longer private and owner-only, runners taken off: {names} (commented "
                f"out in {extra_manifest()}; delete the '# suspended ...: ' prefix to put one back)")
        else:
            log(f"would take off (no longer private and owner-only): {names}")
    return bad


def leftover(inst: dict) -> str | None:
    """What a cut-off run.sh up left behind (<container>.previous, or a paused container), or a Docker
    state that cannot be read. Only reported: whether to keep the new or the previous container is the
    owner's call, and the instance is left alone until it is cleared."""
    c = inst["container"]
    check = ("docker inspect --type container " + c + ".previous >/dev/null 2>&1 && echo previous && exit 0; "
             "r=$(docker inspect --type container -f '{{.State.Paused}}' " + c + " 2>&1) || "
             "case $r in *'No such container'*) echo none; exit 0 ;; *) echo unreadable; exit 0 ;; esac; "
             "[ \"$r\" = true ] && echo paused || echo none")
    result = subprocess.run(["ssh", "-o", "BatchMode=yes", inst["host"], check], capture_output=True,
                            text=True, timeout=60)
    found = result.stdout.strip() if result.returncode == 0 else "unreadable"
    return {
        "previous": f"{c}.previous is left from a cut-off update: keep the old one (docker rm {c} "
                    f"2>/dev/null; docker rename {c}.previous {c} && docker start {c}) or the new one "
                    f"(docker rm {c}.previous)",
        "paused": f"{c} is paused (an update was cut off during its idle check): docker unpause {c}",
        "unreadable": "the Docker state cannot be read",
    }.get(found)


def only_names(inst: dict, here: Path | None = None) -> set[str] | None:
    """Runner names of runners-<instance>-only.txt (as run.sh reads it), or None: the instance runs them all."""
    path = (here or HERE) / f"runners{'-' + inst['instance'] if inst['instance'] else ''}-only.txt"
    if not path.is_file():
        return None
    return {name for line in path.read_text().splitlines() for name in line.split("#", 1)[0].split()}


def for_instance(inst: dict, specs: list[str], here: Path | None = None) -> list[str]:
    """The manifest entries this instance runs (instance 2 on VM 210 carries only the busy repositories)."""
    keep = only_names(inst, here)
    return specs if keep is None else [s for s in specs if s.split("=", 1)[0] in keep]


def container_settings(inst: dict) -> dict | None:
    """The running container's RUNNERS and resource settings; None if it is not running there."""
    fmt = "{{json .Id}}\t{{json .State.Running}}\t{{json .State.Restarting}}\t{{json .Config.Env}}\t{{json .HostConfig}}\t{{json .Mounts}}"
    result = subprocess.run(["ssh", "-o", "BatchMode=yes", inst["host"], "docker", "inspect",
                             "--type", "container", "--format", f"'{fmt}'", inst["container"]],
                            capture_output=True, text=True, timeout=60)
    if result.returncode != 0:
        return None
    container_id, running, restarting, env, host, mounts = (json.loads(part) for part in result.stdout.strip().split("\t"))
    # A container between restarts runs no job: counted as not running (the run fails and says so).
    if not running or restarting:
        return None
    # Only RUNNERS is read from the environment; nothing else from it is kept or printed.
    runners = next((e.split("=", 1)[1] for e in env if e.startswith("RUNNERS=")), "")
    config = next((m for m in mounts if m.get("Destination") == "/runner-config"), None)
    if config is None:
        raise RuntimeError(f"{inst['container']} on {inst['host']}: no /runner-config mount")
    bind = next((b for b in host.get("Binds") or [] if b.split(":")[1:2] == ["/runner-config"]), "")
    tmpfs = (host.get("Tmpfs") or {}).get("/_work", "")
    size = re.search(r"size=([0-9]+[kmgKMG]?)(?:,|$)", tmpfs)
    if tmpfs and not size:
        raise RuntimeError(f"{inst['container']} on {inst['host']}: cannot read the /_work size: {tmpfs}")
    return {
        "runners": runners,
        "id": container_id,
        "state": str(Path(config["Source"]).parent),
        # 0 is Docker's "no limit": kept as 0, so run.sh does not fall back to its own defaults.
        "memory": f"{host['Memory'] // 2**20}m" if host.get("Memory") else "0",
        "cpus": f"{host['NanoCpus'] / 1e9:g}" if host.get("NanoCpus") else "0",
        "tmpfs": size.group(1) if size else "",
        "selinux": "1" if re.search(r":[^:]*[zZ][^:]*$", bind) else "",
    }


def saved_names(inst: dict, state: str) -> set[str]:
    """Runner names with a saved registration on the host (folders of the config volume)."""
    result = subprocess.run(["ssh", "-o", "BatchMode=yes", inst["host"], "ls", "-1", f"'{state}/config'"],
                            capture_output=True, text=True, timeout=60)
    if result.returncode != 0:
        raise RuntimeError(f"cannot list saved registrations on {inst['host']}")
    return set(result.stdout.split())


def run_sh(inst: dict, env: dict, action: str, timeout: int) -> subprocess.CompletedProcess[str]:
    """run.sh; past the timeout it gets TERM first, so its exit trap unpauses and releases the lock."""
    # Its own process group: on a timeout the hanging child (docker, gh) gets the signal too.
    proc = subprocess.Popen(["bash", str(HERE / "run.sh"), action], env=env, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True, start_new_session=True)
    CHILDREN.append(proc)
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGTERM)
        try:
            out, err = proc.communicate(timeout=120)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
            out, err = proc.communicate()
        err += f"\nrun.sh {action}: stopped after {timeout} s"
        return subprocess.CompletedProcess(proc.args, 124, out, err)
    finally:
        CHILDREN.remove(proc)
    return subprocess.CompletedProcess(proc.args, proc.returncode, out, err)


CHILDREN: list[subprocess.Popen] = []


def stop_children(signum: int, _frame: object) -> None:
    """launchctl bootout (TERM): pass it on to a run.sh in progress and let its exit trap finish."""
    for proc in list(CHILDREN):
        try:
            os.killpg(proc.pid, signal.SIGTERM)
            proc.wait(timeout=110)
        except (ProcessLookupError, subprocess.TimeoutExpired):
            pass
    sys.exit(128 + signum)


def update_instance(inst: dict, settings: dict) -> int:
    env = {**os.environ, "DOCKER_HOST": f"ssh://{inst['host']}", "CI_RUNNER_STATE": settings["state"],
           "CI_RUNNER_IDLE_WAIT": str(IDLE_WAIT)}
    # DOCKER_CONTEXT would win over DOCKER_HOST and point run.sh at another Docker.
    for var in ("CI_RUNNER_INSTANCE", "DOCKER_CONTEXT"):
        env.pop(var, None)
    if inst["instance"]:
        env["CI_RUNNER_INSTANCE"] = inst["instance"]
    # Run by run.sh after the idle wait, just before registering: the owner-only check again.
    # run.sh stops if the container changed since it was read (another update finished meanwhile).
    env["CI_RUNNER_EXPECT_ID"] = settings["id"]
    env["CI_RUNNER_PRECHECK"] = f"{shlex.quote(sys.executable)} {shlex.quote(str(Path(__file__).resolve()))} --check-owner-only"
    for key, var in (("memory", "CI_RUNNER_MEMORY"), ("cpus", "CI_RUNNER_CPUS"),
                     ("tmpfs", "CI_RUNNER_WORK_TMPFS"), ("selinux", "CI_RUNNER_SELINUX")):
        env.pop(var, None)
        if settings[key]:
            env[var] = settings[key]
    result = run_sh(inst, env, "up", IDLE_WAIT + 1200)
    for line in (result.stdout + result.stderr).splitlines()[-5:]:
        log(f"  {inst['container']}: {line}")
    return result.returncode


def verify_online(runners: str, inst: dict, tries: int) -> bool:
    """Wait for GitHub to show the instance's repository runners online. A container updated in a run
    that could not confirm this stays on the pending list and is checked again on the next runs."""
    offline: list[str] = []
    # One deadline over the GitHub calls and the pauses (a slow API cannot stretch the wait).
    deadline = time.monotonic() + tries * ONLINE_PAUSE + 60
    for attempt in range(tries):
        try:
            offline = check_online(runners, inst, deadline)
        except (RuntimeError, subprocess.TimeoutExpired) as error:
            offline = [str(error)]
        if not offline:
            return True
        if attempt + 1 < tries:
            if time.monotonic() + ONLINE_PAUSE > deadline:
                break
            time.sleep(ONLINE_PAUSE)
    log(f"{inst['container']}: not online: {' '.join(offline)[:300]}")
    return False


def pending(update: dict | None = None) -> dict:
    data = json.loads(PENDING.read_text()) if PENDING.exists() else {}
    if update is not None:
        data = {**data, **update}
        data = {k: v for k, v in data.items() if v}
        PENDING.parent.mkdir(parents=True, exist_ok=True)
        tmp = PENDING.with_suffix(".tmp")
        tmp.write_text(json.dumps(data))
        os.replace(tmp, PENDING)  # never a half-written file
    return data


def check_online(runners: str, inst: dict, deadline: float | None = None) -> list[str]:
    """Runners of this instance that GitHub does not show online. Org runners are left out: the gh
    login cannot list them (admin:org), and they share the container with the repository runners."""
    prefix = f"local{inst['instance']}-"
    offline = []
    for spec in runners.split():
        name, url = spec.split("=", 1)
        path = url.removeprefix("https://github.com/")
        if "/" not in path:
            continue
        left = 60 if deadline is None else min(60, deadline - time.monotonic())
        if left <= 0:
            raise RuntimeError("online check: out of time")
        data = gh_json(f"repos/{path}/actions/runners?per_page=100", left) or {}
        if not any(r["name"] == prefix + name and r["status"] == "online" for r in data.get("runners", [])):
            offline.append(prefix + name)
    return offline


def reconcile(apply: bool) -> int:
    if shutil.which("bash") is None or subprocess.run(
            ["bash", "-c", "((BASH_VERSINFO[0] >= 4))"]).returncode != 0:
        raise RuntimeError("needs bash 4 or newer first on PATH (macOS: brew install bash)")
    # Only when GitHub confirms it (an error stops the run with nothing changed).
    flagged = take_off_shared(apply)
    runners, slots = load_manifest()
    settings: dict[str, dict | None] = {}
    blocked: set[str] = set()
    for inst in INSTANCES:
        problem = leftover(inst)
        if problem:
            # Left alone (no swap, no unpause): a run.sh up may still be running by hand.
            log(f"ACTION NEEDED: {inst['container']} on {inst['host']}: {problem}; skipped until then")
            blocked.add(inst["container"])
            settings[inst["container"]] = None
        else:
            settings[inst["container"]] = container_settings(inst)
    used: set[str] = set()
    for inst in INSTANCES:
        if settings[inst["container"]]:
            used |= saved_names(inst, settings[inst["container"]]["state"])
    asking = repos_asking(candidate_repos(runners))
    log(f"{len(asking)} private repositories ask for the homelab runners")
    additions = missing(asking, runners, used)
    if additions and not all(settings.values()):
        # A new name must not match a saved registration on a host that cannot be read now.
        log("an instance is not running: no runner added this run")
        additions = []
    if additions:
        total = len(runners.split()) + len(additions)
        if total > slots:
            # Only the new entries wait; the instances still follow the current list.
            log(f"ACTION NEEDED: {total} runners would exceed the image's {slots} slots (raise ARG "
                f"RUNNER_SLOTS in the Dockerfile); not added: {' '.join(n for n, _ in additions)}")
            additions = []
            flagged = flagged or ["slots"]
    if additions:
        for name, url in additions:
            log(f"{'add' if apply else 'would add'} {name}={url}")
        if apply:
            # Read again just before writing: an entry added by hand meanwhile is not written twice.
            runners, slots = load_manifest()
            additions = missing(asking, runners, used)
            if len(runners.split()) + len(additions) > slots:
                log(f"ACTION NEEDED: no room in the image's {slots} slots; not added: "
                    f"{' '.join(n for n, _ in additions)}")
                additions = []
                flagged = flagged or ["slots"]
            if additions:
                append_additions(additions)
            runners, _ = load_manifest()
    status = 1 if flagged else 0
    for inst in INSTANCES:
        current_settings = settings[inst["container"]]
        if current_settings is None:
            if inst["container"] not in blocked:
                log(f"{inst['container']} is not running on {inst['host']}: skipped")
            status = 1
            continue
        current = current_settings["runners"].split()
        # A dry run shows the instances as --apply would leave them (taken-off entries out).
        wanted = for_instance(inst, runners.split() if apply else [s for s in runners.split() if s not in flagged] + [
            f"{n}={u}" for n, u in additions])
        # Order does not matter (registrations are kept by name), so only a changed set restarts.
        if set(current) == set(wanted):
            log(f"{inst['container']} on {inst['host']}: up to date ({len(current)} runners)")
            if apply and pending().get(inst["container"]):
                ok = verify_online(" ".join(current), inst, 1)
                pending({inst["container"]: not ok})
                status = status if ok else 1
            continue
        new = [s.split("=", 1)[0] for s in wanted if s not in current]
        gone = [s.split("=", 1)[0] for s in current if s not in wanted]
        log(f"{inst['container']} on {inst['host']}: {'updating' if apply else 'would update'}"
            f" (new: {' '.join(new) or '-'}; removed: {' '.join(gone) or '-'})")
        if not apply:
            continue
        # Checked again just before each update: a repository shared since the start of the run
        # is taken off before this update.
        if take_off_shared(apply):
            status = 1
            runners, _ = load_manifest()
            wanted = for_instance(inst, runners.split())
            if set(current) == set(wanted):
                log(f"{inst['container']} on {inst['host']}: up to date ({len(current)} runners)")
                continue
        # Pending until GitHub shows the runners online: also after a failed or cut-off update.
        pending({inst["container"]: True})
        code = update_instance(inst, current_settings)
        if code == 75:
            log(f"{inst['container']}: busy, will retry on the next run")
            continue
        if code != 0:
            log(f"{inst['container']}: update failed ({code}); see the lines above")
            status = 1
            continue
        # What the new container really runs (the list may have changed since `wanted` was read).
        started = container_settings(inst)
        if started is None:
            log(f"{inst['container']}: not running after the update; stays on the to-verify list")
            status = 1
            continue
        if verify_online(started["runners"], inst, ONLINE_TRIES):
            pending({inst["container"]: False})
            log(f"{inst['container']}: updated, every repository runner online")
        else:
            status = 1
    return status


def locked_reconcile(apply: bool) -> int:
    """One run at a time (launchd and a run by hand), from reading the lists to the last update."""
    LOCK.parent.mkdir(parents=True, exist_ok=True)
    with LOCK.open("w") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log("another reconcile run is in progress: nothing done")
            return 0
        return reconcile(apply)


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
		<key>CI_RUNNER_RECONCILE_VIA</key>
		<string>tailscale</string>
		<key>CI_RUNNER_EXTRA_MANIFEST</key>
		<string>{escape(str(extra_manifest().resolve()))}</string>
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
    # The job is given this file by path, so it must exist (an empty one adds nothing).
    extra = extra_manifest().resolve()
    if not extra.exists():
        extra.parent.mkdir(parents=True, exist_ok=True)
        extra.touch(mode=0o600)
    target.write_text(plist)
    uid = os.getuid()
    subprocess.run(["launchctl", "bootout", f"gui/{uid}/{LAUNCH_LABEL}"], capture_output=True)
    subprocess.run(["launchctl", "bootstrap", f"gui/{uid}", str(target)], check=True)
    print(f"installed {target} (every 30 min, log {logfile})")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--apply", action="store_true", help="add missing runners and update instances")
    parser.add_argument("--install-schedule", action="store_true", help="install the macOS launchd job")
    parser.add_argument("--check-owner-only", action="store_true",
                        help="exit 1 if a personal entry of the additions file is no longer owner-only")
    args = parser.parse_args()
    if args.check_owner_only:
        flagged = no_longer_owner_only(os.environ.get("RUNNERS"))
        if flagged:
            log(f"no longer private and owner-only: {', '.join(flagged)}")
        return 1 if flagged else 0
    if args.install_schedule:
        install_schedule()
        return 0
    signal.signal(signal.SIGTERM, stop_children)
    if os.environ.get("CI_RUNNER_RECONCILE") == "off":
        log("CI_RUNNER_RECONCILE=off: nothing done")
        return 0
    try:
        return locked_reconcile(args.apply)
    except (RuntimeError, subprocess.SubprocessError) as error:
        log(f"error: {error}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
