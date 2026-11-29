#!/usr/bin/env python3
"""Contract tests for the Vercel anti-scraping firewall rollout (anti-scraping plan S1/S3)."""

from __future__ import annotations

import importlib.util
import json
import re
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
MODULE_PATH = ROOT / "scripts" / "platform" / "vercel_firewall_rollout.py"
SPEC = importlib.util.spec_from_file_location("vercel_firewall_rollout", MODULE_PATH)
if SPEC is None or SPEC.loader is None:
    raise RuntimeError(f"Unable to load {MODULE_PATH}")
fw = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(fw)


class FakeCli:
    """Records Vercel CLI calls and answers them from a small script."""

    def __init__(self, existing=(), publish_digest: str | None = "ab12cd", fail_on=None, pending=0,
                 config_reply=None, rules=None, preview=None):
        self.calls: list[list[str]] = []
        self.existing = list(existing)
        self.pending = pending
        self.config_reply = config_reply
        self.rules = rules
        self.preview = preview
        self.draft: dict = {}  # rules written with --data, as the CLI's draft would hold them
        self.tamper = None     # optional callable(draft) run before the draft is read back
        self.publish_digest = publish_digest
        self.fail_on = fail_on

    def __call__(self, args):
        self.calls.append(list(args))
        if self.fail_on and self.fail_on in args:
            return 1, "Error: boom"
        if args[:2] == ["api", "/v9/projects/site-a/domains?limit=100"]:
            return 0, json.dumps({"domains": [{"name": "site-a.vercel.app"}]})  # no custom domain
        if args[:2] == ["api", "/v9/projects/site-a"]:
            return 0, json.dumps({"id": "prj_1", "name": "site-a"})
        if args[0] == "api" and "firewall/config/active" in args[1]:
            if self.config_reply:
                return self.config_reply
            return 0, json.dumps({"rules": [{"name": n} for n in self.existing]})
        if args[:3] == ["firewall", "rules", "list"]:
            rules = self.rules if self.rules is not None else [{"name": n} for n in self.existing]
            if self.draft:
                if self.tamper:
                    self.tamper(self.draft)
                merged = {r["name"]: r for r in rules}
                merged.update(self.draft)
                rules = list(merged.values())
            return 0, json.dumps({"rules": rules, "pendingChanges": self.pending})
        if args[:2] == ["firewall", "rules"] and "--data" in args:
            rule = json.loads(args[args.index("--data") + 1])
            if args[2] == "update":
                self.draft.pop(args[3], None)
            self.draft[rule["name"]] = rule
        if args[:2] == ["firewall", "publish"] and "--effects-digest" not in args:
            if self.publish_digest is None:
                return 0, "No pending changes"
            lines = self.preview or ['~ Modified rule "allow-machine-paths"',
                                     '    + Condition: path matches regex ^/og(/|$)',
                                     '    - Condition: IP address equals 17.0.0.0/8',
                                     '~ Set Bot Protection to Log']
            body = "\n".join(f"  {line}" for line in lines)
            top = len([line for line in lines if not line.startswith(" ")])
            return 1, (f"Changes to be published ({top}):\n\n{body}\n\n"
                       f'"effects": ["Makes {top} draft changes live for site-a immediately."]\n'
                       f"--confirm-name site-a --effects-digest {self.publish_digest}")
        if args[:2] == ["firewall", "publish"]:
            return 0, "Success! Firewall config published"
        return 0, "Success!"

    def writes(self):
        return [c for c in self.calls if c[0] == "firewall" and c[1] in ("rules", "publish") and c[2:3] != ["list"]]


class StandardRulesTest(unittest.TestCase):
    def _bypassed(self, path):
        groups = fw.bypass_rule()["conditionGroup"]
        return any(len(g["conditions"]) == 1 and re.search(g["conditions"][0]["value"], path) for g in groups)

    def _rate_limited(self, path):
        conds = fw.rate_limit_rule()["conditionGroup"][0]["conditions"]
        for c in conds:
            hit = path.startswith(c["value"]) if c["op"] == "pre" else bool(re.search(c["value"], path))
            if hit == bool(c.get("neg")):
                return False
        return True

    def test_bypass_rule_keeps_machine_paths_open(self):
        for path in ("/api/mcp", "/api/mcp/sse", "/api/hooks/telegram", "/api/webhook", "/api/stripe/webhook",
                     "/api/line", "/api/cron/daily", "/.well-known/security.txt", "/robots.txt", "/sitemap.xml",
                     "/sitemap-0.xml", "/blog/sitemap/1.xml", "/feed.xml",
                     "/rss-th.xml", "/projects-rss.xml", "/projects-rss-th.xml", "/favicon.ico", "/manifest.webmanifest",
                     "/icon", "/icon.png", "/icon1.svg", "/apple-icon.png", "/og", "/og/post-1",
                     "/og.png", "/og-image.svg", "/icon-192.png", "/icon-512.png", "/apple-touch-icon.png",
                     "/opengraph-image", "/blog/post/opengraph-image-abc12", "/twitter-image.png"):
            self.assertTrue(self._bypassed(path), path)

    def test_bypass_rule_does_not_open_ordinary_pages(self):
        # Security review 2026-11-29: unanchored prefixes let pages inherit the bypass.
        for path in ("/", "/iconic-design", "/og-story", "/rss", "/my-feed.html", "/products.xml", "/ogre", "/manifesto", "/favicon-gallery",
                     "/sitemap-page", "/products.xml.html", "/api/mcpx", "/api/hooksmith", "/blog/post",
                     "/api/data", "/robots.txt.bak", "/opengraph-images/gallery"):
            self.assertFalse(self._bypassed(path), path)

    def test_search_crawler_bypass_needs_its_network_not_just_the_user_agent(self):
        groups = fw.bypass_rule()["conditionGroup"]
        ua_groups = [g for g in groups if any(c["type"] == "user_agent" for c in g["conditions"])]
        self.assertEqual(len(ua_groups), 1)
        conds = {c["type"]: c for c in ua_groups[0]["conditions"]}
        self.assertEqual(conds["user_agent"]["value"], "Applebot")
        # Apple's published Applebot ranges, not all of Apple's 17.0.0.0/8 (Codex review 2026-11-29).
        self.assertEqual(conds["ip_address"]["op"], "inc")
        self.assertIn("17.241.208.160/27", conds["ip_address"]["value"])
        self.assertNotIn("17.0.0.0/8", conds["ip_address"]["value"])
        values = [str(c["value"]) for g in groups for c in g["conditions"]]
        self.assertFalse([v for v in values if "Diffbot" in v])

    def test_rate_limit_skips_machine_paths_whatever_the_rule_order(self):
        # Vercel keeps rule order on update, so the bypass rule may run after the rate limit.
        for path in ("/api/webhook", "/api/mcp", "/robots.txt", "/sitemap.xml", "/rss-th.xml"):
            self.assertFalse(self._rate_limited(path), path)
        for path in ("/", "/blog/post", "/api/data"):
            self.assertTrue(self._rate_limited(path), path)

    def test_rate_limit_rule_logs_only_during_s2(self):
        rl = fw.rate_limit_rule()["action"]["mitigate"]
        self.assertEqual(rl["action"], "rate_limit")
        self.assertEqual(rl["rateLimit"]["limit"], 300)
        self.assertEqual(rl["rateLimit"]["window"], 60)
        self.assertEqual(rl["rateLimit"]["action"], "log")

    def test_enforce_mode_switches_rate_limit_and_bot_protection_to_challenge(self):
        self.assertEqual(fw.rate_limit_rule(mode="enforce")["action"]["mitigate"]["rateLimit"]["action"], "challenge")
        cmds = fw.build_plan("site-a", existing=set(), mode="enforce")
        bot = [c for c in cmds if "bot-protection" in c][0]
        self.assertEqual(bot[bot.index("--action") + 1], "challenge")


class DenyTrainingUaTest(unittest.TestCase):
    def test_deny_rule_blocks_crawlers_the_ai_ruleset_misses(self):
        rule = fw.deny_training_ua_rule()
        self.assertEqual(rule["name"], "deny-ai-training-ua")
        self.assertEqual(rule["action"]["mitigate"]["action"], "deny")
        uas = {c["value"] for g in rule["conditionGroup"] for c in g["conditions"] if c["type"] == "user_agent"}
        self.assertEqual(uas, {"MistralAI-Training", "KimiBot"})

    def test_deny_rule_never_covers_robots_whatever_the_rule_order(self):
        # Vercel keeps rule order on update; the deny rule excludes machine paths itself.
        for group in fw.deny_training_ua_rule()["conditionGroup"]:
            path = [c for c in group["conditions"] if c["type"] == "path"][0]
            self.assertTrue(path["neg"])
            for p in ("/robots.txt", "/sitemap.xml", "/.well-known/security.txt"):
                self.assertTrue(re.search(path["value"], p), p)
            self.assertFalse(re.search(path["value"], "/blog/post"))

    def test_plan_adds_the_deny_rule_once_and_updates_it_later(self):
        new = [c for c in fw.build_plan("site-a", existing=set()) if "deny-ai-training-ua" in " ".join(c)]
        self.assertEqual([c[:3] for c in new], [["firewall", "rules", "add"]])
        again = fw.build_plan("site-a", existing={"allow-machine-paths", "rate-limit-pages", "deny-ai-training-ua"})
        self.assertIn(["firewall", "rules", "update", "deny-ai-training-ua"], [c[:4] for c in again])

    def test_no_room_for_the_deny_rule_is_a_conflict(self):
        rules = [{"name": "allow-machine-paths"}, {"name": "rate-limit-pages",
                  "action": {"mitigate": {"action": "rate_limit"}}}, {"name": "site-geo-block"}]
        cli = FakeCli(rules=rules)
        with tempfile.TemporaryDirectory() as d:
            result = fw.apply_project("site-a", cli, Path(d), apply=True)
        self.assertEqual(result["status"], "failed")
        self.assertIn("site-geo-block", result["error"])
        self.assertEqual(cli.writes(), [])

    def test_rule_count_includes_a_spike_rule_that_stays(self):
        rl = {"mitigate": {"action": "rate_limit"}}
        rules = [{"name": "allow-machine-paths"}, {"name": "rate-limit-pages", "action": rl},
                 {"name": "spike-rate-limit-pages", "action": rl}]
        cli = FakeCli(rules=rules)
        with tempfile.TemporaryDirectory() as d:
            result = fw.apply_project("site-a", cli, Path(d), apply=False)
        self.assertEqual(result["status"], "failed")
        self.assertIn("limit 3", result["error"])

    def test_higher_plan_limit_leaves_room(self):
        rules = [{"name": "allow-machine-paths"}, {"name": "site-geo-block"}]
        cli = FakeCli(rules=rules)
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(fw.apply_project("site-a", cli, Path(d), apply=False)["status"], "failed")
            ok = fw.apply_project("site-a", cli, Path(d), apply=False, rule_limit=40)
        self.assertEqual(ok["status"], "planned")

    def test_publish_preview_accepts_the_deny_rule(self):
        fw.check_preview('  + Added rule "deny-ai-training-ua"\n"Makes 1 draft change live"')


class PlanTest(unittest.TestCase):
    def test_new_project_adds_rules_and_sets_managed_rulesets(self):
        cmds = fw.build_plan("site-a", existing=set())
        adds = [c for c in cmds if c[:3] == ["firewall", "rules", "add"]]
        self.assertEqual(len(adds), 3)
        joined = [" ".join(c) for c in cmds]
        self.assertTrue(any("ai-bots --category ai-crawlers --action deny" in j for j in joined))
        self.assertTrue(any("ai-bots --category ai-assistants --action allow" in j for j in joined))
        self.assertTrue(all("--project" in c and "site-a" in c for c in cmds))

    def test_existing_rules_are_updated_not_duplicated(self):
        cmds = fw.build_plan("site-a", existing={"allow-machine-paths", "rate-limit-pages"})
        adds = [c for c in cmds if c[:3] == ["firewall", "rules", "add"]]
        self.assertEqual([json.loads(c[c.index("--data") + 1])["name"] for c in adds], ["deny-ai-training-ua"])
        updates = [c for c in cmds if c[:3] == ["firewall", "rules", "update"] and "--data" in c]
        self.assertEqual({c[3] for c in updates}, {"allow-machine-paths", "rate-limit-pages"})


    def test_other_rate_limit_rule_is_rewritten_because_hobby_allows_one(self):
        rules = [{"id": "rule_spike_1", "name": "spike-rate-limit-pages",
                  "action": {"mitigate": {"action": "rate_limit"}}},
                 {"id": "rule_b", "name": "allow-machine-paths", "action": {"mitigate": {"action": "bypass"}}}]
        target = fw.other_rate_limit_rule(rules)
        self.assertEqual(target, "rule_spike_1")
        cmds = fw.build_plan("site-a", existing={"allow-machine-paths", "spike-rate-limit-pages"},
                             rate_limit_target=target)
        adds = [c for c in cmds if c[:3] == ["firewall", "rules", "add"]]
        self.assertEqual([json.loads(c[c.index("--data") + 1])["name"] for c in adds], ["deny-ai-training-ua"])
        self.assertIn(["firewall", "rules", "update", "rule_spike_1"], [c[:4] for c in cmds])


class ApplyTest(unittest.TestCase):
    def test_dry_run_writes_nothing(self):
        cli = FakeCli()
        with tempfile.TemporaryDirectory() as d:
            result = fw.apply_project("site-a", cli, Path(d), apply=False)
            self.assertEqual(result["status"], "planned")
            self.assertEqual(cli.writes(), [])
            self.assertEqual(list(Path(d).iterdir()), [])

    def test_apply_backs_up_then_publishes_with_digest(self):
        cli = FakeCli(existing=["allow-machine-paths"])
        with tempfile.TemporaryDirectory() as d:
            result = fw.apply_project("site-a", cli, Path(d), apply=True)
            files = list(Path(d).glob("site-a.*.json"))
            self.assertEqual(len(files), 1)
            backup = json.loads(files[0].read_text())
            self.assertEqual(backup["rules"][0]["name"], "allow-machine-paths")
        self.assertEqual(result["status"], "published")
        confirm = cli.calls[-1]
        self.assertEqual(confirm[:2], ["firewall", "publish"])
        self.assertIn("ab12cd", confirm)
        self.assertEqual(confirm[confirm.index("--confirm-name") + 1], "site-a")

    def test_existing_draft_is_never_published_with_the_rollout(self):
        cli = FakeCli(pending=2)
        with tempfile.TemporaryDirectory() as d:
            result = fw.apply_project("site-a", cli, Path(d), apply=True)
        self.assertEqual(result["status"], "failed")
        self.assertIn("draft", result["error"])
        self.assertEqual(cli.writes(), [])

    def test_draft_rule_disabled_by_someone_else_is_not_published(self):
        cli = FakeCli()
        cli.tamper = lambda draft: draft["deny-ai-training-ua"].update(active=False)
        with tempfile.TemporaryDirectory() as d:
            result = fw.apply_project("site-a", cli, Path(d), apply=True)
        self.assertEqual(result["status"], "failed")
        self.assertIn("deny-ai-training-ua", result["error"])
        self.assertFalse([c for c in cli.calls if "--effects-digest" in c])  # preview only, never confirmed

    def test_rate_limit_keys_and_algo_must_match_the_plan(self):
        cli = FakeCli()
        cli.tamper = lambda draft: draft["rate-limit-pages"]["action"]["mitigate"]["rateLimit"].update(keys=["ja4"])
        with tempfile.TemporaryDirectory() as d:
            result = fw.apply_project("site-a", cli, Path(d), apply=True)
        self.assertEqual(result["status"], "failed")
        self.assertIn("rate-limit-pages", result["error"])
        self.assertFalse([c for c in cli.calls if "--effects-digest" in c])

    def test_preview_that_disables_a_rollout_rule_is_refused(self):
        with self.assertRaises(RuntimeError):
            fw.check_preview('  ~ Disabled rule "deny-ai-training-ua"\n"Makes 1 draft change live"')

    def test_site_rule_sharing_a_rollout_name_is_a_conflict(self):
        rl = {"mitigate": {"action": "rate_limit"}}
        rules = [{"name": "rate-limit-pages", "action": rl}, {"name": "deny-ai-training-ua", "action": rl}]
        cli = FakeCli(rules=rules)
        with tempfile.TemporaryDirectory() as d:
            result = fw.apply_project("site-a", cli, Path(d), apply=True)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(cli.writes(), [])

    def test_draft_saved_by_someone_else_mid_rollout_is_not_published(self):
        cli = FakeCli(preview=['~ Modified rule "allow-machine-paths"', '+ Added rule "block-office-ip"'])
        with tempfile.TemporaryDirectory() as d:
            result = fw.apply_project("site-a", cli, Path(d), apply=True)
        self.assertEqual(result["status"], "failed")
        self.assertIn("block-office-ip", result["error"])
        self.assertFalse([c for c in cli.calls if "--effects-digest" in c])

    def test_missing_pending_count_fails_closed(self):
        def run(args):
            if args[:3] == ["firewall", "rules", "list"]:
                return 0, json.dumps({"rules": []})
            return FakeCli()(args)

        with tempfile.TemporaryDirectory() as d:
            result = fw.apply_project("site-a", run, Path(d), apply=True)
        self.assertEqual(result["status"], "failed")
        self.assertIn("pendingChanges", result["error"])

    def test_backup_without_firewall_fields_stops(self):
        cli = FakeCli(config_reply=(0, "Loading teams"))
        with tempfile.TemporaryDirectory() as d:
            result = fw.apply_project("site-a", cli, Path(d), apply=True)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(cli.writes(), [])

    def test_not_found_without_404_is_not_taken_as_unconfigured(self):
        cli = FakeCli(config_reply=(1, "Error: team not found"))
        with tempfile.TemporaryDirectory() as d:
            result = fw.apply_project("site-a", cli, Path(d), apply=True)
        self.assertEqual(result["status"], "failed")

    def test_site_rate_limit_is_a_conflict_even_next_to_the_rollouts(self):
        for rules in ([{"name": "rate-limit-pages", "action": {"mitigate": {"action": "rate_limit"}}},
                       {"name": "login-limit", "action": {"mitigate": {"action": "rate_limit"}}}],
                      [{"name": "spike-rate-limit-pages", "action": {"mitigate": {"action": "rate_limit"}}},
                       {"name": "login-limit", "action": {"mitigate": {"action": "rate_limit"}}}]):
            with self.assertRaises(RuntimeError):
                fw.other_rate_limit_rule(rules)

    def test_unreadable_active_config_stops_before_any_change(self):
        cli = FakeCli(config_reply=(1, "Error: 503 Service Unavailable"))
        with tempfile.TemporaryDirectory() as d:
            result = fw.apply_project("site-a", cli, Path(d), apply=True)
            self.assertEqual(list(Path(d).iterdir()), [])
        self.assertEqual(result["status"], "failed")
        self.assertEqual(cli.writes(), [])

    def test_project_without_config_is_backed_up_as_unconfigured(self):
        cli = FakeCli(config_reply=(1, "Error: Not Found (404)"))
        with tempfile.TemporaryDirectory() as d:
            result = fw.apply_project("site-a", cli, Path(d), apply=True)
            backup = json.loads(next(Path(d).glob("site-a.*.json")).read_text())
        self.assertEqual(result["status"], "published")
        self.assertEqual(backup, {"configured": False})

    def test_second_run_keeps_the_first_restore_point(self):
        with tempfile.TemporaryDirectory() as d:
            fw.apply_project("site-a", FakeCli(), Path(d), apply=True)
            fw.apply_project("site-a", FakeCli(), Path(d), apply=True)
            self.assertEqual(len(list(Path(d).glob("site-a.*.json"))), 2)

    def test_site_owned_rate_limit_rule_is_a_conflict_not_rewritten(self):
        rules = [{"id": "rule_login", "name": "login-limit", "action": {"mitigate": {"action": "rate_limit"}}}]
        cli = FakeCli(rules=rules)
        with tempfile.TemporaryDirectory() as d:
            result = fw.apply_project("site-a", cli, Path(d), apply=True)
        self.assertEqual(result["status"], "failed")
        self.assertIn("login-limit", result["error"])
        self.assertEqual(cli.writes(), [])

    def test_dry_run_shows_rule_names_and_actions(self):
        log = fw.apply_project("site-a", FakeCli(), Path("/nonexistent"), apply=False)["plan"]
        enforce = fw.apply_project("site-a", FakeCli(), Path("/nonexistent"), apply=False, mode="enforce")["plan"]
        self.assertIn("add rate-limit-pages (rate_limit, log)", log)
        self.assertIn("add rate-limit-pages (rate_limit, challenge)", enforce)
        self.assertIn("update bot-protection --action challenge", enforce)

    def test_failed_rule_change_stops_before_publish(self):
        cli = FakeCli(fail_on="bot-protection")
        with tempfile.TemporaryDirectory() as d:
            result = fw.apply_project("site-a", cli, Path(d), apply=True)
        self.assertEqual(result["status"], "failed")
        self.assertIn("bot-protection", result["error"])
        self.assertFalse([c for c in cli.calls if c[:2] == ["firewall", "publish"]])

    def test_publish_without_digest_is_reported_as_nochange(self):
        cli = FakeCli(publish_digest=None)

        def run(args):
            if args[:2] == ["firewall", "publish"]:
                cli.calls.append(list(args))
                return 0, "No pending changes"
            return cli(args)

        with tempfile.TemporaryDirectory() as d:
            result = fw.apply_project("site-a", run, Path(d), apply=True)
        self.assertEqual(result["status"], "nochange")


class CliOutputTest(unittest.TestCase):
    def test_json_is_read_from_noisy_cli_output(self):
        out = 'Loading teams\n{"rules": [{"name": "a"}]}\n<claude-code-hint v="1" />\n'
        self.assertEqual(fw._json(out), {"rules": [{"name": "a"}]})


class ProjectsTest(unittest.TestCase):
    def test_list_projects_follows_pagination(self):
        pages = {
            "/v9/projects?limit=100": {"projects": [{"name": "a"}, {"name": "b"}], "pagination": {"next": 42}},
            "/v9/projects?limit=100&until=42": {"projects": [{"name": "c"}], "pagination": {"next": None}},
        }

        def run(args):
            return 0, json.dumps(pages[args[1]])

        self.assertEqual(fw.list_projects(run), ["a", "b", "c"])


class CheckTest(unittest.TestCase):
    def test_check_expects_training_crawler_blocked_and_search_allowed(self):
        statuses = {fw.TRAINING_UA: 403, fw.MISSED_TRAINING_UA: 403, fw.MISSED_TRAINING_UA_2: 403, fw.SPOOFED_UA: 403,
                    fw.SEARCH_UA: 200, fw.BROWSER_UA: 200}
        self.assertEqual(fw.check_host("x.example", lambda host, ua: statuses[ua])["verdict"], "ok")
        statuses[fw.MISSED_TRAINING_UA] = 200
        self.assertEqual(fw.check_host("x.example", lambda host, ua: statuses[ua])["verdict"], "ai-crawler-open")
        statuses[fw.MISSED_TRAINING_UA] = 403
        statuses[fw.MISSED_TRAINING_UA_2] = 200  # KimiBot through: not ok
        self.assertEqual(fw.check_host("x.example", lambda host, ua: statuses[ua])["verdict"], "ai-crawler-open")
        statuses[fw.MISSED_TRAINING_UA_2] = 403
        self.assertEqual(fw.check_host("x.example", lambda host, ua: statuses[ua])["verdict"], "ok")
        statuses[fw.TRAINING_UA] = 200
        self.assertEqual(fw.check_host("x.example", lambda host, ua: statuses[ua])["verdict"], "ai-crawler-open")
        statuses[fw.TRAINING_UA] = 403
        statuses[fw.SPOOFED_UA] = 200
        self.assertEqual(fw.check_host("x.example", lambda host, ua: statuses[ua])["verdict"], "spoofable-bypass")
        statuses[fw.SPOOFED_UA] = 429
        self.assertEqual(fw.check_host("x.example", lambda host, ua: statuses[ua])["verdict"], "inconclusive")
        statuses[fw.SPOOFED_UA] = 403
        statuses[fw.SEARCH_UA] = 403
        self.assertEqual(fw.check_host("x.example", lambda host, ua: statuses[ua])["verdict"], "search-blocked")
        # Deployment Protection: every probe refused is not a pass.
        all_refused = fw.check_host("x.example", lambda host, ua: 401)
        self.assertEqual(all_refused["verdict"], "inconclusive")


def _dom(name, redirect=None, branch=None):
    return {"name": name, "redirect": redirect, "gitBranch": branch, "verified": True}


class BehindCloudflareTest(unittest.TestCase):  # anti-scraping plan S2: proxied hosts
    def _cli(self, domains):
        cli = FakeCli()
        base = cli.__call__

        def run(args):
            if args[:2] == ["api", "/v9/projects/site-a/domains?limit=100"]:
                cli.calls.append(list(args))
                return 0, json.dumps({"domains": domains})
            return base(args)

        return cli, run

    def test_enforce_keeps_a_proxied_project_at_log(self):
        cli, run = self._cli([_dom("site-a.vercel.app"), _dom("a.example.com")])
        with tempfile.TemporaryDirectory() as d:
            result = fw.apply_project("site-a", run, Path(d), apply=False, mode="enforce",
                                      cf_probe=lambda host: True)
        self.assertEqual(result["mode"], "log")
        self.assertIn("Cloudflare", result["held_at_log"])
        self.assertIn("update bot-protection --action log", result["plan"])
        self.assertIn("add rate-limit-pages (rate_limit, log)", result["plan"])

    def test_enforce_applies_to_a_project_served_by_vercel_directly(self):
        cli, run = self._cli([_dom("site-a.vercel.app"), _dom("a.example.com")])
        result = fw.apply_project("site-a", run, Path("/nonexistent"), apply=False, mode="enforce",
                                  cf_probe=lambda host: False)
        self.assertEqual(result["mode"], "enforce")
        self.assertIn("update bot-protection --action challenge", result["plan"])

    def test_unknown_proxy_status_fails_closed(self):
        cli, run = self._cli([_dom("a.example.com")])
        result = fw.apply_project("site-a", run, Path("/nonexistent"), apply=False, mode="enforce",
                                  cf_probe=lambda host: None)
        self.assertEqual(result["status"], "failed")
        self.assertIn("proxy", result["error"])

    def test_log_mode_does_not_probe(self):
        result = fw.apply_project("site-a", FakeCli(), Path("/nonexistent"), apply=False,
                                  cf_probe=lambda host: (_ for _ in ()).throw(AssertionError("no probe")))
        self.assertEqual(result["mode"], "log")


class SingleHostTest(unittest.TestCase):  # anti-scraping plan L5
    def test_vercel_app_redirects_to_the_only_custom_domain(self):
        plan = fw.plan_single_host("site-a", [_dom("site-a.vercel.app"), _dom("a.example.com"),
                                              _dom("www.a.example.com", redirect="a.example.com")])
        self.assertEqual(plan, {"project": "site-a", "to": "a.example.com", "from": ["site-a.vercel.app"]})

    def test_no_custom_domain_or_already_redirected_needs_nothing(self):
        self.assertIsNone(fw.plan_single_host("site-a", [_dom("site-a.vercel.app")]))
        done = fw.plan_single_host("site-a", [_dom("site-a.vercel.app", redirect="a.example.com"), _dom("a.example.com")])
        self.assertEqual(done["from"], [])

    def test_several_custom_domains_need_a_named_primary(self):
        doms = [_dom("site-a.vercel.app"), _dom("a.example.com"), _dom("b.example.com")]
        with self.assertRaises(RuntimeError):
            fw.plan_single_host("site-a", doms)
        self.assertEqual(fw.plan_single_host("site-a", doms, primary="b.example.com")["to"], "b.example.com")
        with self.assertRaises(RuntimeError):  # a primary the project does not serve
            fw.plan_single_host("site-a", doms, primary="c.example.com")

    def test_branch_domains_are_not_touched(self):
        plan = fw.plan_single_host("site-a", [_dom("site-a.vercel.app"), _dom("site-a-git-dev.vercel.app", branch="dev"),
                                              _dom("a.example.com")])
        self.assertEqual(plan["from"], ["site-a.vercel.app"])

    def test_apply_backs_up_patches_and_reads_back(self):
        calls = []
        state = {"site-a.vercel.app": {"name": "site-a.vercel.app", "redirect": None}}

        def run(args):
            calls.append(args)
            if args[:2] == ["api", "/v9/projects/site-a/domains?limit=100"]:
                return 0, json.dumps({"domains": [dict(state["site-a.vercel.app"], gitBranch=None),
                                                  _dom("a.example.com")]})
            if args[0] == "api" and "-X" in args:
                assert args[args.index("-X") + 1] == "PATCH"
                assert "/v9/projects/site-a/domains/site-a.vercel.app" in args
                fields = [args[i + 1] for i, x in enumerate(args) if x in ("-f", "-F")]
                body = {k: (int(v) if v.isdigit() else v) for k, v in (f.split("=", 1) for f in fields)}
                state["site-a.vercel.app"].update(body)
                return 0, json.dumps(state["site-a.vercel.app"])
            if args[:2] == ["api", "/v9/projects/site-a/domains/site-a.vercel.app"]:
                return 0, json.dumps(state["site-a.vercel.app"])
            return 1, "unexpected"

        with tempfile.TemporaryDirectory() as d:
            result = fw.apply_single_host("site-a", run, Path(d), apply=True, hop=lambda url: (200, None))
            backup = json.loads(next(Path(d).glob("site-a.domains.*.json")).read_text())
        self.assertEqual(result["status"], "redirected")
        self.assertEqual(backup["site-a.vercel.app"]["redirect"], None)
        self.assertEqual(state["site-a.vercel.app"]["redirect"], "a.example.com")
        self.assertEqual(state["site-a.vercel.app"]["redirectStatusCode"], 308)

    def test_primary_that_does_not_serve_the_site_is_never_the_target(self):
        def run(args):
            if "-X" in args:
                raise AssertionError("must not redirect to a dead domain")
            return 0, json.dumps({"domains": [_dom("site-a.vercel.app"), _dom("a.example.com")]})

        for status in (None, 404, 503):
            with tempfile.TemporaryDirectory() as d:
                result = fw.apply_single_host("site-a", run, Path(d), apply=True, hop=lambda url, s=status: (s, None))
            self.assertEqual(result["status"], "failed")
            self.assertIn("does not serve", result["error"])

    def test_first_hop_reports_dns_failure_instead_of_raising(self):
        self.assertEqual(fw.first_hop("https://no-such-host.invalid/"), (None, None))

    def test_dry_run_changes_nothing(self):
        def run(args):
            if "-X" in args:
                raise AssertionError("dry run must not write")
            return 0, json.dumps({"domains": [_dom("site-a.vercel.app"), _dom("a.example.com")]})

        result = fw.apply_single_host("site-a", run, Path("/nonexistent"), apply=False)
        self.assertEqual(result, {"project": "site-a", "status": "planned", "to": "a.example.com",
                                  "from": ["site-a.vercel.app"]})

    def test_check_single_host_expects_a_308_to_the_primary(self):
        self.assertEqual(fw.check_single_host("site-a.vercel.app", "a.example.com",
                                              lambda url: (308, "https://a.example.com/")), "ok")
        self.assertEqual(fw.check_single_host("site-a.vercel.app", "a.example.com",
                                              lambda url: (200, None)), "not-redirected")


class MainTest(unittest.TestCase):
    def test_apply_needs_an_approval_reference(self):
        with self.assertRaises(SystemExit):
            fw.main(["site-a", "--apply"])

    def test_single_host_mode_runs_only_the_l5_change_and_honours_exclude(self):
        seen = []
        original = fw.apply_single_host
        fw.apply_single_host = lambda project, *args: seen.append((project, args[-1])) or {"project": project,
                                                                                          "status": "planned"}
        try:
            fw.main(["a", "b", "c", "--single-host", "--exclude", "b", "--primary", "c=c.example.com"])
        finally:
            fw.apply_single_host = original
        self.assertEqual(sorted(seen), [("a", None), ("c", "c.example.com")])

    def test_check_needs_a_host(self):
        with self.assertRaises(SystemExit):
            fw.main(["--check"])

    def test_each_project_runs_once(self):
        seen = []

        def fake_apply(project, *args):
            seen.append(project)
            return {"project": project, "status": "planned"}

        original = fw.apply_project
        fw.apply_project = fake_apply
        try:
            fw.main(["site-a", "site-a", "site-b", "--jobs", "2"])
        finally:
            fw.apply_project = original
        self.assertEqual(sorted(seen), ["site-a", "site-b"])


if __name__ == "__main__":
    unittest.main()
