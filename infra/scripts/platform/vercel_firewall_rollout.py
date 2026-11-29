#!/usr/bin/env python3
"""Apply the anti-scraping firewall standard to Vercel projects (anti-scraping plan S1/S3/S4).

The standard, per project (fits the Hobby plan: 3 custom rules, 1 rate-limit rule):

- custom rule ``allow-machine-paths`` (bypass): MCP, webhook/cron/payment hooks, feeds, sitemap,
  OG images and well-known paths (anchored regexes), and Applebot only from its published ranges
  (Vercel's "AI Crawlers" ruleset also lists it; a User-Agent alone is spoofable) skip the bot rules;
- custom rule ``rate-limit-pages``: 300 requests / 60 s per IP on every path except those machine
  paths (``log`` in S2, ``challenge`` in S4);
- managed ``bot-protection``: ``log`` in S2, ``challenge`` in S4;
- custom rule ``deny-ai-training-ua``: deny MistralAI-Training and KimiBot, which the AI Crawlers
  ruleset misses;
- managed ``ai-bots``: AI crawlers (training) ``deny``, AI assistants ``allow`` (owner decision D-1).

``--single-host`` (plan L5) instead redirects each project's production ``vercel.app`` domain with a
308 to its custom domain (``--primary`` when it has several, ``--exclude`` for hosts used as an API).

The script drives the Vercel CLI (``vercel firewall``; needs 68.0.0 or newer for ``--category``).
It is a dry run unless ``--apply`` (with ``--approval``) is given. A project with unpublished draft
changes, an unreadable active config, or a rate-limit rule of its own is skipped as failed, so the
rollout never publishes someone else's draft or replaces a site's own limit. With ``--apply`` it saves
the active config to ``--backup-dir/<project>.<UTC time>.json`` (default
``~/.local/state/vercel-firewall-backups``; restore by publishing that file back), upserts the rules,
and publishes with the effects digest the CLI asks for.

Usage:
    python3 vercel_firewall_rollout.py site-a site-b            # show the plan, change nothing
    python3 vercel_firewall_rollout.py --all --apply --jobs 4 --approval "owner 2026-11-29 chat"
    python3 vercel_firewall_rollout.py --mode enforce site-a --apply --approval "..."   # S4: challenge
    python3 vercel_firewall_rollout.py --check host.example.com  # GPTBot + spoofed 403, search 200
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
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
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
    r"^/(robots\.txt|favicon\.ico|manifest\.(webmanifest|json))$",
    r"^/([\w-]+-)?(feed|rss|atom)(-[\w]+)*\.xml$",
    r"^/(apple-)?icon\d*(\.\w+)?$",
    # Static image files that link previews and manifests name, e.g. /og.png, /og-image.svg, /icon-192.png.
    r"^/(og|og-image|icon|apple-icon|apple-touch-icon)(-[\w-]+)?\.(png|jpe?g|svg|webp|gif|ico)$",
    r"^/og(/|$)",
    r"(^|/)sitemap[\w-]*(/[\w-]+)?\.xml$",
    r"(^|/)(opengraph|twitter)-image(-\w+)?(\.\w+)?$",
)
# Applebot is a search crawler that Vercel's AI Crawlers ruleset also lists. A User-Agent is trivial
# to spoof, so the bypass also needs one of the ranges Apple publishes for Applebot
# (https://search.developer.apple.com/applebot.json, linked from https://support.apple.com/en-us/119829;
# copied 2026-11-29, creationTime 2026-09-15). Diffbot publishes no stable range and is not bypassed.
APPLEBOT_RANGES_URL = "https://search.developer.apple.com/applebot.json"
APPLEBOT_IPV4 = (
    "17.241.208.160/27", "17.241.193.160/27", "17.241.200.160/27", "17.166.192.48/28", "17.166.240.48/28",
    "17.166.248.48/28", "17.166.20.0/24", "17.166.21.0/24", "17.166.22.0/24", "17.166.23.0/24",
    "17.166.24.0/24", "17.166.25.0/24", "17.166.232.0/24", "17.166.233.0/24", "17.166.234.0/24",
    "17.166.235.0/24", "17.166.236.0/24", "17.166.237.0/24", "17.166.150.0/24", "17.166.151.0/24",
    "17.166.152.0/24", "17.166.153.0/24", "17.166.154.0/24", "17.166.155.0/24",
)
# Rate-limit rules this rollout created earlier under another name (S0 spike); any other rate-limit
# rule belongs to the site and is reported as a conflict, never rewritten.
OWNED_RATE_LIMIT_NAMES = ("rate-limit-pages", "spike-rate-limit-pages")
# Training crawlers that Vercel's AI Crawlers ruleset does not block (tested 2026-11-29: both got 200).
# A deny by user agent cannot be abused by spoofing, so the user agent alone is enough here.
DENY_TRAINING_UAS = ("MistralAI-Training", "KimiBot")
HOBBY_CUSTOM_RULE_LIMIT = 3

TRAINING_UA = "Mozilla/5.0 (compatible; GPTBot/1.2; +https://openai.com/gptbot) firewall-rollout-check/1"
SEARCH_UA = "Mozilla/5.0 (compatible; Googlebot/2.1; +http://www.google.com/bot.html) firewall-rollout-check/1"
# A training crawler the AI Crawlers ruleset misses; the deny-ai-training-ua rule must block it.
MISSED_TRAINING_UA = "Mozilla/5.0 (compatible; MistralAI-Training/1.0; +https://docs.mistral.ai/robots) firewall-rollout-check/1"
MISSED_TRAINING_UA_2 = "Mozilla/5.0 (compatible; KimiBot/1.0) firewall-rollout-check/1"
# A scraper pretending to be a bypassed crawler; must be blocked like any training crawler.
SPOOFED_UA = "Mozilla/5.0 (compatible; GPTBot/1.2; Applebot/0.1) firewall-rollout-check/1"
BROWSER_UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"


def _group(kind: str, op: str, value: str) -> dict:
    return {"conditions": [{"type": kind, "op": op, "value": value}]}


def bypass_rule() -> dict:
    groups = [_group("path", "re", pattern) for pattern in BYPASS_PATH_PATTERNS]
    groups.append({"conditions": [{"type": "user_agent", "op": "sub", "value": "Applebot"},
                                  {"type": "ip_address", "op": "inc", "value": list(APPLEBOT_IPV4)}]})
    return {
        "name": "allow-machine-paths",
        "description": "anti-scraping: MCP, webhook/cron, feeds, sitemap, OG and well-known paths, and "
                       "Applebot from its published ranges, skip bot rules",
        "active": True,
        "conditionGroup": groups,
        "action": {"mitigate": {"action": "bypass"}},
    }


def machine_paths_regex() -> str:
    return "|".join(f"({p})" for p in BYPASS_PATH_PATTERNS)


def rate_limit_rule(mode: str = "log") -> dict:
    action = "challenge" if mode == "enforce" else "log"
    return {
        "name": "rate-limit-pages",
        "description": f"anti-scraping: per-IP page rate limit ({action})",
        "active": True,
        # The machine paths are excluded here too, so they are never counted or challenged even when
        # this rule is evaluated before allow-machine-paths (rule order is kept on update).
        "conditionGroup": [{"conditions": [{"type": "path", "op": "pre", "value": "/"},
                                           {"type": "path", "op": "re", "neg": True,
                                            "value": machine_paths_regex()}]}],
        "action": {"mitigate": {"action": "rate_limit", "rateLimit": {
            "algo": "fixed_window", "window": 60, "limit": 300, "keys": ["ip"], "action": action}}},
    }


def deny_training_ua_rule() -> dict:
    return {
        "name": "deny-ai-training-ua",
        "description": "anti-scraping: deny training crawlers the AI Crawlers ruleset misses "
                       "(MistralAI-Training, KimiBot)",
        "active": True,
        # Machine paths are excluded in the rule itself, so these crawlers can still read robots.txt
        # whatever order Vercel keeps the rules in.
        "conditionGroup": [{"conditions": [{"type": "user_agent", "op": "sub", "value": ua},
                                           {"type": "path", "op": "re", "neg": True, "value": machine_paths_regex()}]}
                           for ua in DENY_TRAINING_UAS],
        "action": {"mitigate": {"action": "deny"}},
    }


def build_plan(project: str, existing: set[str], mode: str = "log",
               rate_limit_target: str | None = None) -> list[list[str]]:
    """CLI calls (without ``vercel``) that bring one project to the standard, before publish.

    ``rate_limit_target`` names an existing rate-limit rule under another name: Hobby allows one
    rate-limit rule per project, so that rule is rewritten (and renamed) instead of adding a second.
    """
    scope = ["--project", project, "--yes"]
    cmds = []
    for rule in (bypass_rule(), rate_limit_rule(mode), deny_training_ua_rule()):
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


def existing_rules(project: str, run: Runner) -> tuple[list[dict], int]:
    """Custom rules and the number of unpublished draft changes (fails closed if the CLI omits it)."""
    rc, out = run(["firewall", "rules", "list", "--project", project, "--json"])
    if rc:
        raise RuntimeError(f"rules list: {out.strip()[-200:]}")
    data = _json(out)
    pending = data.get("pendingChanges")
    if not isinstance(pending, int) or isinstance(pending, bool):
        raise RuntimeError("rules list: no pendingChanges count, cannot tell whether a draft exists")
    return data.get("rules") or data.get("customRules") or [], pending


def other_rate_limit_rule(rules: list[dict]) -> str | None:
    """The rollout's rate-limit rule to rewrite when it is not named rate-limit-pages yet.

    Every rate-limit rule is checked first: one the site owns is a conflict, whatever its position.
    """
    limits = [r for r in rules if ((r.get("action") or {}).get("mitigate") or {}).get("action") == "rate_limit"]
    foreign = [r.get("name") for r in limits if r.get("name") not in OWNED_RATE_LIMIT_NAMES]
    if foreign:
        raise RuntimeError(f"conflict: rate-limit rule(s) {foreign} are not the rollout's "
                           "(Hobby allows one); change them by hand")
    if any(r.get("name") == "rate-limit-pages" for r in limits):
        return None
    owned = [r for r in limits if r.get("name") in OWNED_RATE_LIMIT_NAMES]
    return (owned[0].get("id") or owned[0].get("name")) if owned else None


def backup_active(project: str, run: Runner, backup_dir: Path) -> Path:
    """Save the active config; stop unless it was read or the API says there is none (404)."""
    rc, out = run(["api", f"/v9/projects/{project}"])
    if rc:
        raise RuntimeError(f"project lookup: {out.strip()[-200:]}")
    pid = _json(out)["id"]
    rc, out = run(["api", f"/v1/security/firewall/config/active?projectId={pid}"])
    config = _json(out) if rc == 0 else None
    if config is not None and not {"rules", "managedRules", "version"} & set(config):
        raise RuntimeError("backup: active config has no firewall fields, nothing changed")
    if config is None and re.search(r"\b404\b", out):
        # The project lookup above succeeded in the same scope, so a 404 here is the missing config.
        config = {"configured": False}
    elif config is None:
        raise RuntimeError(f"backup: active config unreadable, nothing changed: {out.strip()[-200:]}")
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    path = backup_dir / f"{project}.{stamp}.json"  # never overwrite an earlier restore point
    path.write_text(json.dumps(config, indent=2) + "\n")
    return path


ROLLOUT_RULE_NAMES = ("allow-machine-paths", *OWNED_RATE_LIMIT_NAMES, "deny-ai-training-ua")


def _conditions(rule: dict) -> list:
    return [sorted((c.get("type"), c.get("op"), json.dumps(c.get("value"), sort_keys=True), bool(c.get("neg")))
                   for c in g.get("conditions", [])) for g in rule.get("conditionGroup", [])]


def _mitigate(rule: dict) -> tuple:
    m = (rule.get("action") or {}).get("mitigate") or {}
    rl = m.get("rateLimit") or {}
    return (m.get("action"), rl.get("action"), rl.get("limit"), rl.get("window"), rl.get("algo"),
            tuple(sorted(rl.get("keys") or [])))


def verify_draft(project: str, run: Runner, planned: list[dict]) -> None:
    """The draft about to be published must hold the rollout's rules exactly as planned (enabled)."""
    rules, _ = existing_rules(project, run)
    by_name = {r.get("name"): r for r in rules}
    for want in planned:
        got = by_name.get(want["name"])
        if got is None or not got.get("active", False) or _mitigate(got) != _mitigate(want) \
                or _conditions(got) != _conditions(want):
            raise RuntimeError(f"draft rule {want['name']!r} differs from the plan, nothing published")


def check_preview(out: str) -> None:
    """Every change the publish preview lists must be the rollout's; the digest binds to this preview."""
    # Top-level change lines are indented two spaces; condition details under them are deeper.
    changes = re.findall(r"^ {2}[+~-] (.+)$", out, re.M)
    count = re.search(r"Makes (\d+) draft change", out)
    if not changes or not count or int(count.group(1)) != len(changes):
        raise RuntimeError("publish preview unreadable, nothing published")
    for change in changes:
        rule = re.search(r'rule "([^"]+)"', change)
        if re.search(r"\b(Disabled|Removed|Deleted)\b", change):
            raise RuntimeError(f"publish preview disables or removes a rule: {change.strip()[:120]}")
        if rule and rule.group(1) in ROLLOUT_RULE_NAMES:
            continue
        if not rule and re.search(r"Bot Protection|AI (Bots|Crawlers|Assistants)", change, re.I):
            continue
        raise RuntimeError(f"publish preview has a change that is not the rollout's: {change.strip()[:120]}")


def publish(project: str, run: Runner, planned: list[dict] | None = None) -> str:
    """Publish pending changes; the CLI refuses the first call and names the effects digest."""
    rc, out = run(["firewall", "publish", "--project", project, "--yes"])
    if rc == 0 and re.search(r"Success!.*published", out):
        raise RuntimeError("publish went live without a preview to check")
    digest = re.search(r"effects-digest\s+([0-9a-f]+)", out)
    if digest:
        check_preview(out)
        if planned:  # read the draft back after the digest was issued, right before confirming it
            verify_draft(project, run, planned)
    else:
        if re.search(r"no (pending )?changes", out, re.I):
            return "nochange"
        raise RuntimeError(f"publish: {out.strip()[-200:]}")
    rc, out = run(["firewall", "publish", "--project", project, "--confirm-name", project,
                   "--effects-digest", digest.group(1), "--yes"])
    if rc:
        raise RuntimeError(f"publish confirm: {out.strip()[-200:]}")
    return "published"


def describe(cmd: list[str]) -> str:
    """One readable line per planned change: rule, add/update, and the action it sets."""
    if "--data" in cmd:
        rule = json.loads(cmd[cmd.index("--data") + 1])
        mitigate = rule["action"]["mitigate"]
        action = (mitigate.get("rateLimit") or {}).get("action", mitigate["action"])
        return f"{cmd[2]} {rule['name']} ({mitigate['action']}, {action})"
    extra = " ".join(cmd[4:cmd.index("--project")])
    return f"update {cmd[3]} {extra}"


def behind_cloudflare(host: str) -> bool | None:
    """True when the host is served through the Cloudflare proxy (cf-ray header); None if unreachable."""
    req = urllib.request.Request(f"https://{host}/", headers={"User-Agent": BROWSER_UA}, method="HEAD")
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return resp.headers.get("cf-ray") is not None
    except urllib.error.HTTPError as err:
        return err.headers.get("cf-ray") is not None
    except (urllib.error.URLError, OSError):
        return None


def proxied_hosts(project: str, run: Runner, cf_probe: Callable[[str], "bool | None"]) -> list[str]:
    """Custom domains of the project that sit behind Cloudflare; raises when none could be checked."""
    rc, out = run(["api", f"/v9/projects/{project}/domains?limit=100"])
    domains = _json(out).get("domains") if rc == 0 else None
    if not isinstance(domains, list):
        raise RuntimeError("proxy check: no domain list, enforce not applied")
    custom = [d["name"] for d in domains if not d["name"].endswith(".vercel.app") and not d.get("gitBranch")]
    if not custom:
        return []
    seen = {h: cf_probe(h) for h in custom}
    if all(v is None for v in seen.values()):
        raise RuntimeError(f"proxy check: none of {custom} answered, enforce not applied")
    return [h for h, v in seen.items() if v]


def apply_project(project: str, run: Runner, backup_dir: Path, apply: bool, mode: str = "log",
                  rule_limit: int = HOBBY_CUSTOM_RULE_LIMIT,
                  cf_probe: Callable[[str], "bool | None"] = behind_cloudflare) -> dict:
    held = None
    try:
        if mode == "enforce":
            # Behind the Cloudflare proxy Vercel sees Cloudflare's IPs (and TLS), so a per-IP limit or a bot
            # challenge would hit every visitor at once. Those projects stay at log; Cloudflare rate-limits them.
            proxied = proxied_hosts(project, run, cf_probe)
            if proxied:
                held = f"behind Cloudflare proxy ({', '.join(proxied)}): Vercel sees Cloudflare IPs"
                mode = "log"
        rules, pending = existing_rules(project, run)
        if pending:
            # publish would ship someone else's unpublished draft together with the rollout.
            raise RuntimeError(f"project has {pending} unpublished draft change(s); publish or discard them first")
        existing = {r.get("name", "") for r in rules}
        planned_kind = {"allow-machine-paths": "bypass", "rate-limit-pages": "rate_limit",
                        "deny-ai-training-ua": "deny"}
        for r in rules:  # a site rule that only shares the name is never rewritten into ours
            kind = ((r.get("action") or {}).get("mitigate") or {}).get("action")
            if r.get("name") in planned_kind and kind and kind != planned_kind[r["name"]]:
                raise RuntimeError(f"conflict: rule {r['name']!r} is a {kind} rule, not the rollout's")
        other_rate_limit_rule(rules)  # raises on any rate-limit rule the site owns
        target = None if "rate-limit-pages" in existing else other_rate_limit_rule(rules)
        plan = build_plan(project, existing, mode, target)
        adds = sum(1 for c in plan if c[:3] == ["firewall", "rules", "add"])
        if len(rules) + adds > rule_limit:  # count every rule that stays, then what the plan adds
            others = sorted(n for n in existing if n not in ("allow-machine-paths", "rate-limit-pages",
                                                               "deny-ai-training-ua"))
            raise RuntimeError(f"conflict: {len(rules)} custom rules + {adds} new > limit {rule_limit}; "
                               f"other rules: {others}")
        if not apply:
            result = {"project": project, "status": "planned", "mode": mode, "plan": [describe(c) for c in plan]}
            if held:
                result["held_at_log"] = held
            return result
        backup = backup_active(project, run, backup_dir)
        for cmd in plan:
            rc, out = run(cmd)
            if rc:
                raise RuntimeError(f"{' '.join(cmd[:4])}: {out.strip()[-200:]}")
        planned = [bypass_rule(), rate_limit_rule(mode), deny_training_ua_rule()]
        result = {"project": project, "status": publish(project, run, planned), "mode": mode, "backup": str(backup)}
        if held:
            result["held_at_log"] = held
        return result
    except Exception as ex:  # one project failing must not stop the rollout
        return {"project": project, "status": "failed", "error": str(ex)[:300]}


# --- L5: one host per site --------------------------------------------------------------------
# The production ``<project>.vercel.app`` domain answers 308 to the site's custom domain, so scrapers
# and search engines see one host. A project-domain redirect is configuration only: no deploy.


def plan_single_host(project: str, domains: list[dict], primary: str | None = None) -> dict | None:
    """Which vercel.app domains to redirect, and where; None when the project has no custom domain."""
    production = [d for d in domains if not d.get("gitBranch")]
    custom = [d["name"] for d in production if not d["name"].endswith(".vercel.app") and not d.get("redirect")]
    if not custom:
        return None
    if primary and primary not in custom:
        raise RuntimeError(f"primary {primary!r} is not a custom domain the project serves: {custom}")
    if not primary and len(custom) > 1:
        raise RuntimeError(f"several custom domains {custom}: name the primary with --primary {project}=<domain>")
    to = primary or custom[0]
    todo = [d["name"] for d in production if d["name"].endswith(".vercel.app") and d.get("redirect") != to]
    return {"project": project, "to": to, "from": todo}


def apply_single_host(project: str, run: Runner, backup_dir: Path, apply: bool, primary: str | None = None,
                      hop: "Callable[[str], tuple] | None" = None) -> dict:
    try:
        rc, out = run(["api", f"/v9/projects/{project}/domains?limit=100"])
        if rc:
            raise RuntimeError(f"domains: {out.strip()[-200:]}")
        domains = _json(out).get("domains")
        if not isinstance(domains, list):
            raise RuntimeError("domains: no domain list, nothing changed")
        plan = plan_single_host(project, domains, primary)
        if plan is None:
            return {"project": project, "status": "skipped", "reason": "no custom domain"}
        if not apply:
            return {"project": project, "status": "planned", "to": plan["to"], "from": plan["from"]}
        if not plan["from"]:
            return {"project": project, "status": "nochange", "to": plan["to"]}
        # Never send the only working host to a domain that does not serve the site (2026-11-29: two
        # projects had custom domains with no DNS; their vercel.app was briefly redirected and reverted).
        status, _ = (hop or first_hop)(f"https://{plan['to']}/")
        if status is None or not (200 <= status < 400):
            raise RuntimeError(f"primary {plan['to']} does not serve the site (status {status}), nothing changed")
        backup_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        backup = backup_dir / f"{project}.domains.{stamp}.json"
        backup.write_text(json.dumps({d["name"]: d for d in domains}, indent=2) + "\n")
        for name in plan["from"]:
            path = f"/v9/projects/{project}/domains/{name}"
            rc, out = run(["api", "-X", "PATCH", path, "-f", f"redirect={plan['to']}", "-F", "redirectStatusCode=308"])
            if rc:
                raise RuntimeError(f"patch {name}: {out.strip()[-200:]}")
            rc, out = run(["api", path])
            got = _json(out) if rc == 0 else {}
            if got.get("redirect") != plan["to"] or got.get("redirectStatusCode") != 308:
                raise RuntimeError(f"{name} did not read back as a 308 to {plan['to']}")
        return {"project": project, "status": "redirected", "to": plan["to"], "from": plan["from"],
                "backup": str(backup)}
    except Exception as ex:
        return {"project": project, "status": "failed", "error": str(ex)[:300]}


def first_hop(url: str) -> tuple[int, str | None]:
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs):
            return None

    opener = urllib.request.build_opener(NoRedirect)
    try:
        with opener.open(urllib.request.Request(url, headers={"User-Agent": BROWSER_UA}), timeout=20) as resp:
            return resp.status, resp.headers.get("location")
    except urllib.error.HTTPError as err:
        return err.code, err.headers.get("location")
    except (urllib.error.URLError, OSError):
        return None, None  # DNS, TLS or connection failure


def check_single_host(host: str, primary: str, hop: Callable[[str], tuple] = first_hop) -> str:
    status, location = hop(f"https://{host}/")
    if status == 308 and urllib.parse.urlsplit(location or "").hostname == primary:
        return "ok"
    return "not-redirected"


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
    got = {"training": status(host, TRAINING_UA), "missed": status(host, MISSED_TRAINING_UA),
           "missed_kimi": status(host, MISSED_TRAINING_UA_2),
           "spoofed": status(host, SPOOFED_UA),
           "search": status(host, SEARCH_UA), "browser": status(host, BROWSER_UA)}
    if got["browser"] >= 400:
        verdict = "inconclusive"  # e.g. Deployment Protection: every probe is refused
    elif got["search"] >= 400:
        verdict = "search-blocked"
    elif min(got["training"], got["missed"], got["missed_kimi"]) < 400:
        verdict = "ai-crawler-open"
    elif got["spoofed"] < 400:
        verdict = "spoofable-bypass"
    elif {got["training"], got["missed"], got["missed_kimi"], got["spoofed"]} != {403}:
        verdict = "inconclusive"  # 429/5xx says nothing about the AI Crawlers rule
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
    ap.add_argument("--custom-rule-limit", type=int, default=HOBBY_CUSTOM_RULE_LIMIT,
                    help="custom rules the plan allows per project (Hobby 3; raise it for Pro/Enterprise)")
    ap.add_argument("--single-host", action="store_true",
                    help="L5: redirect each project's production vercel.app domain (308) to its custom domain")
    ap.add_argument("--primary", action="append", default=[], metavar="PROJECT=DOMAIN",
                    help="with --single-host: the custom domain to keep for a project that has several")
    ap.add_argument("--exclude", action="append", default=[], metavar="PROJECT",
                    help="skip this project (e.g. its vercel.app host is called as an API or allowed in CORS)")
    ap.add_argument("--approval", help="with --apply: who approved this change and where (recorded in each result)")
    ap.add_argument("--cli", default=os.environ.get("VERCEL_CLI", DEFAULT_CLI))
    args = ap.parse_args(argv)

    if args.check:
        if not args.projects:
            ap.error("--check needs at least one host")
        results = [check_host(h) for h in args.projects]
        print(json.dumps(results, indent=2))
        return 0 if all(r["verdict"] == "ok" for r in results) else 1

    if args.apply and not (args.approval or "").strip():
        ap.error("--apply changes production firewalls: pass --approval '<who> <date> <where>'")
    run = cli_runner(args.cli)
    projects = list(dict.fromkeys(list_projects(run) if args.all else args.projects))  # each project once
    projects = [p for p in projects if p not in set(args.exclude)]
    primaries = dict(x.split("=", 1) for x in args.primary)
    if not projects:
        ap.error("name projects or pass --all")
    failed = 0
    reported: set = set()
    futures: list = []

    def report(future) -> None:
        nonlocal failed
        result = future.result()
        if args.apply:
            result["approval"] = args.approval
        failed += result["status"] == "failed"
        reported.add(future)
        print(json.dumps(result, ensure_ascii=False), flush=True)

    pool = ThreadPoolExecutor(max_workers=max(1, args.jobs))
    try:
        if args.single_host:
            futures = [pool.submit(apply_single_host, p, run, args.backup_dir, args.apply, primaries.get(p))
                       for p in projects]
        else:
            futures = [pool.submit(apply_project, p, run, args.backup_dir, args.apply, args.mode,
                                   args.custom_rule_limit) for p in projects]
        for future in as_completed(futures):
            report(future)
    except KeyboardInterrupt:
        pool.shutdown(wait=True, cancel_futures=True)  # projects not started yet are not touched
        for future in futures:  # projects already running finished; say what they changed
            if future not in reported and not future.cancelled():
                report(future)
        print(json.dumps({"status": "interrupted"}), flush=True)
        return 130
    pool.shutdown(wait=True)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
