#!/usr/bin/env python3
"""Apply the anti-scraping firewall standard to Vercel projects (anti-scraping plan S1/S3/S4).

The standard, per project (fits the Hobby plan: 3 custom rules, 1 rate-limit rule):

- custom rule ``allow-machine-paths`` (bypass): MCP, webhook/cron/payment hooks, feeds, sitemap,
  OG images and well-known paths (anchored regexes), and Applebot only from Apple's 17.0.0.0/8
  (Vercel's "AI Crawlers" ruleset also lists it; a User-Agent alone is spoofable) skip the bot rules;
- custom rule ``rate-limit-pages``: 300 requests / 60 s per IP (``log`` in S2, ``challenge`` in S4);
- managed ``bot-protection``: ``log`` in S2, ``challenge`` in S4;
- managed ``ai-bots``: AI crawlers (training) ``deny``, AI assistants ``allow`` (owner decision D-1).

The script drives the Vercel CLI (``vercel firewall``; needs 68.0.0 or newer for ``--category``).
It is a dry run unless ``--apply`` is given. With ``--apply`` it first saves the active config of each
project to ``--backup-dir/<project>.json`` (default ``~/.local/state/vercel-firewall-backups``) (restore by publishing that file back), then upserts the
rules and publishes with the effects digest the CLI asks for.

Usage:
    python3 vercel_firewall_rollout.py site-a site-b            # show the plan, change nothing
    python3 vercel_firewall_rollout.py --all --apply             # every project in the scope
    python3 vercel_firewall_rollout.py --mode enforce site-a --apply   # S4: challenge instead of log
    python3 vercel_firewall_rollout.py --check host.example.com  # live probe: GPTBot 403, search 200
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import subprocess
import sys
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Callable

Runner = Callable[[list[str]], "tuple[int, str]"]

DEFAULT_CLI = "npx -y vercel@68.0.0"
# Paths that must stay open to every client (webhooks, MCP, crawlers fetching robots/sitemaps,
# link-preview bots fetching OG images). Anchored regexes, so a page such as /iconic or /og-story
# does not inherit the bypass (security review 2026-11-29).
BYPASS_PATH_PATTERNS = (
    r"^/api/(mcp|hooks?|webhooks?|cron|stripe|line)(/|$)",
    r"^/\.well-known/",
    r"^/(robots\.txt|favicon\.ico|manifest\.(webmanifest|json)|(feed|rss|atom)\.xml)$",
    r"^/(apple-)?icon\d*(\.\w+)?$",
    r"^/og(/|$)",
    r"(^|/)sitemap[\w-]*(/[\w-]+)?\.xml$",
    r"(^|/)(opengraph|twitter)-image(-\w+)?(\.\w+)?$",
)
# Search crawlers that Vercel's AI Crawlers ruleset also lists. A User-Agent is trivial to spoof,
# so the bypass needs the crawler's published network too. Applebot crawls from Apple's 17.0.0.0/8;
# Diffbot publishes no stable range, so it is not bypassed (it falls under the AI crawler deny).
VERIFIED_SEARCH_CRAWLERS = (("Applebot", "17.0.0.0/8"),)

TRAINING_UA = "Mozilla/5.0 (compatible; GPTBot/1.2; +https://openai.com/gptbot) firewall-rollout-check/1"
SEARCH_UA = "Mozilla/5.0 (compatible; Googlebot/2.1; +http://www.google.com/bot.html) firewall-rollout-check/1"
# A scraper pretending to be a bypassed crawler; must be blocked like any training crawler.
SPOOFED_UA = "Mozilla/5.0 (compatible; GPTBot/1.2; Applebot/0.1) firewall-rollout-check/1"
BROWSER_UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"


def _group(kind: str, op: str, value: str) -> dict:
    return {"conditions": [{"type": kind, "op": op, "value": value}]}


def bypass_rule() -> dict:
    groups = [_group("path", "re", pattern) for pattern in BYPASS_PATH_PATTERNS]
    groups += [{"conditions": [{"type": "user_agent", "op": "sub", "value": ua},
                               {"type": "ip_address", "op": "eq", "value": cidr}]}
               for ua, cidr in VERIFIED_SEARCH_CRAWLERS]
    return {
        "name": "allow-machine-paths",
        "description": "anti-scraping: MCP, webhook/cron, feeds, sitemap, OG and well-known paths, and "
                       "Applebot from Apple's network, skip bot rules",
        "active": True,
        "conditionGroup": groups,
        "action": {"mitigate": {"action": "bypass"}},
    }


def rate_limit_rule(mode: str = "log") -> dict:
    action = "challenge" if mode == "enforce" else "log"
    return {
        "name": "rate-limit-pages",
        "description": f"anti-scraping: per-IP page rate limit ({action})",
        "active": True,
        "conditionGroup": [_group("path", "pre", "/")],
        "action": {"mitigate": {"action": "rate_limit", "rateLimit": {
            "algo": "fixed_window", "window": 60, "limit": 300, "keys": ["ip"], "action": action}}},
    }


def build_plan(project: str, existing: set[str], mode: str = "log",
               rate_limit_target: str | None = None) -> list[list[str]]:
    """CLI calls (without ``vercel``) that bring one project to the standard, before publish.

    ``rate_limit_target`` names an existing rate-limit rule under another name: Hobby allows one
    rate-limit rule per project, so that rule is rewritten (and renamed) instead of adding a second.
    """
    scope = ["--project", project, "--yes"]
    cmds = []
    for rule in (bypass_rule(), rate_limit_rule(mode)):
        data = json.dumps(rule, separators=(",", ":"))
        target = rule["name"] if rule["name"] in existing else None
        if target is None and rule["name"] == "rate-limit-pages":
            target = rate_limit_target
        if target:
            cmds.append(["firewall", "rules", "update", target, "--data", data, *scope])
        else:
            cmds.append(["firewall", "rules", "add", "--data", data, *scope])
    bot_action = "challenge" if mode == "enforce" else "log"
    cmds.append(["firewall", "rules", "update", "bot-protection", "--action", bot_action, *scope])
    cmds.append(["firewall", "rules", "update", "ai-bots", "--category", "ai-crawlers", "--action", "deny", *scope])
    cmds.append(["firewall", "rules", "update", "ai-bots", "--category", "ai-assistants", "--action", "allow", *scope])
    return cmds


def _json(out: str) -> dict:
    """First JSON object in CLI output; the CLI prints banners and hints around it."""
    start = out.find("{")
    return json.JSONDecoder().raw_decode(out[start:])[0] if start >= 0 else {}


def existing_rules(project: str, run: Runner) -> list[dict]:
    rc, out = run(["firewall", "rules", "list", "--project", project, "--json"])
    if rc:
        raise RuntimeError(f"rules list: {out.strip()[-200:]}")
    data = _json(out)
    return data.get("rules") or data.get("customRules") or []


def other_rate_limit_rule(rules: list[dict]) -> str | None:
    for r in rules:
        action = ((r.get("action") or {}).get("mitigate") or {}).get("action")
        if action == "rate_limit" and r.get("name") != "rate-limit-pages":
            return r.get("id") or r.get("name")
    return None


def backup_active(project: str, run: Runner, backup_dir: Path) -> Path:
    rc, out = run(["api", f"/v9/projects/{project}"])
    if rc:
        raise RuntimeError(f"project lookup: {out.strip()[-200:]}")
    pid = _json(out)["id"]
    rc, out = run(["api", f"/v1/security/firewall/config/active?projectId={pid}"])
    config = _json(out) if rc == 0 else {"configured": False}
    backup_dir.mkdir(parents=True, exist_ok=True)
    path = backup_dir / f"{project}.json"
    path.write_text(json.dumps(config, indent=2) + "\n")
    return path


def publish(project: str, run: Runner) -> str:
    """Publish pending changes; the CLI refuses the first call and names the effects digest."""
    rc, out = run(["firewall", "publish", "--project", project, "--yes"])
    if "published" in out.lower() and rc == 0:
        return "published"
    digest = re.search(r"effects-digest\s+([0-9a-f]+)", out)
    if not digest:
        if re.search(r"no (pending )?changes", out, re.I):
            return "nochange"
        raise RuntimeError(f"publish: {out.strip()[-200:]}")
    rc, out = run(["firewall", "publish", "--project", project, "--confirm-name", project,
                   "--effects-digest", digest.group(1), "--yes"])
    if rc:
        raise RuntimeError(f"publish confirm: {out.strip()[-200:]}")
    return "published"


def apply_project(project: str, run: Runner, backup_dir: Path, apply: bool, mode: str = "log") -> dict:
    try:
        rules = existing_rules(project, run)
        existing = {r.get("name", "") for r in rules}
        target = None if "rate-limit-pages" in existing else other_rate_limit_rule(rules)
        plan = build_plan(project, existing, mode, target)
        if not apply:
            return {"project": project, "status": "planned", "existing": sorted(existing),
                    "plan": [" ".join(c[:4]) for c in plan]}
        backup = backup_active(project, run, backup_dir)
        for cmd in plan:
            rc, out = run(cmd)
            if rc:
                raise RuntimeError(f"{' '.join(cmd[:4])}: {out.strip()[-200:]}")
        return {"project": project, "status": publish(project, run), "backup": str(backup)}
    except Exception as ex:  # one project failing must not stop the rollout
        return {"project": project, "status": "failed", "error": str(ex)[:300]}


def list_projects(run: Runner) -> list[str]:
    names, url = [], "/v9/projects?limit=100"
    while url:
        rc, out = run(["api", url])
        if rc:
            raise RuntimeError(f"project list: {out.strip()[-200:]}")
        data = _json(out)
        names += [p["name"] for p in data.get("projects", [])]
        nxt = (data.get("pagination") or {}).get("next")
        url = f"/v9/projects?limit=100&until={nxt}" if nxt else ""
    return names


def http_status(host: str, ua: str) -> int:
    req = urllib.request.Request(f"https://{host}/", headers={"User-Agent": ua}, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return resp.status
    except urllib.error.HTTPError as err:
        return err.code


def check_host(host: str, status: Callable[[str, str], int] = http_status) -> dict:
    got = {"training": status(host, TRAINING_UA), "spoofed": status(host, SPOOFED_UA),
           "search": status(host, SEARCH_UA), "browser": status(host, BROWSER_UA)}
    if got["search"] >= 400 and got["browser"] < 400:
        verdict = "search-blocked"
    elif got["training"] != 403:
        verdict = "ai-crawler-open"
    elif got["spoofed"] != 403:
        verdict = "spoofable-bypass"
    else:
        verdict = "ok"
    return {"host": host, **got, "verdict": verdict}


def cli_runner(cli: str) -> Runner:
    base = shlex.split(cli)

    def run(args: list[str]) -> tuple[int, str]:
        r = subprocess.run([*base, *args], capture_output=True, text=True, timeout=300)
        return r.returncode, r.stdout + r.stderr

    return run


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("projects", nargs="*", help="Vercel project names (or hosts with --check)")
    ap.add_argument("--all", action="store_true", help="every project in the CLI's current scope")
    ap.add_argument("--apply", action="store_true", help="change and publish (default: dry run)")
    ap.add_argument("--mode", choices=("log", "enforce"), default="log", help="log = S2, enforce = S4")
    ap.add_argument("--check", action="store_true", help="probe hosts live instead of configuring")
    ap.add_argument("--backup-dir", type=Path, default=Path.home() / ".local/state/vercel-firewall-backups",
                    help="where the active config of each project is saved before a change (outside Git)")
    ap.add_argument("--jobs", type=int, default=1, help="projects changed in parallel")
    ap.add_argument("--cli", default=os.environ.get("VERCEL_CLI", DEFAULT_CLI))
    args = ap.parse_args(argv)

    if args.check:
        results = [check_host(h) for h in args.projects]
        print(json.dumps(results, indent=2))
        return 0 if all(r["verdict"] == "ok" for r in results) else 1

    run = cli_runner(args.cli)
    projects = list_projects(run) if args.all else args.projects
    if not projects:
        ap.error("name projects or pass --all")
    failed = 0
    with ThreadPoolExecutor(max_workers=max(1, args.jobs)) as pool:
        futures = [pool.submit(apply_project, p, run, args.backup_dir, args.apply, args.mode) for p in projects]
        for future in as_completed(futures):
            result = future.result()
            failed += result["status"] == "failed"
            print(json.dumps(result, ensure_ascii=False), flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
