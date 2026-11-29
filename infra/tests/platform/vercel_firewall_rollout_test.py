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

    def __init__(self, existing=(), publish_digest: str | None = "ab12cd", fail_on=None):
        self.calls: list[list[str]] = []
        self.existing = list(existing)
        self.publish_digest = publish_digest
        self.fail_on = fail_on

    def __call__(self, args):
        self.calls.append(list(args))
        if self.fail_on and self.fail_on in args:
            return 1, "Error: boom"
        if args[:2] == ["api", "/v9/projects/site-a"]:
            return 0, json.dumps({"id": "prj_1", "name": "site-a"})
        if args[0] == "api" and "firewall/config/active" in args[1]:
            return 0, json.dumps({"rules": [{"name": n} for n in self.existing]})
        if args[:3] == ["firewall", "rules", "list"]:
            return 0, json.dumps({"rules": [{"name": n} for n in self.existing]})
        if args[:2] == ["firewall", "publish"] and "--effects-digest" not in args:
            return 1, f"Re-run with --confirm-name site-a --effects-digest {self.publish_digest}"
        if args[:2] == ["firewall", "publish"]:
            return 0, "Success! Firewall config published"
        return 0, "Success!"

    def writes(self):
        return [c for c in self.calls if c[0] == "firewall" and c[1] in ("rules", "publish") and c[2:3] != ["list"]]


class StandardRulesTest(unittest.TestCase):
    def _bypassed(self, path):
        groups = fw.bypass_rule()["conditionGroup"]
        return any(len(g["conditions"]) == 1 and re.search(g["conditions"][0]["value"], path) for g in groups)

    def test_bypass_rule_keeps_machine_paths_open(self):
        for path in ("/api/mcp", "/api/mcp/sse", "/api/hooks/telegram", "/api/webhook", "/api/stripe/webhook",
                     "/api/line", "/api/cron/daily", "/.well-known/security.txt", "/robots.txt", "/sitemap.xml",
                     "/sitemap-0.xml", "/blog/sitemap/1.xml", "/feed.xml", "/favicon.ico", "/manifest.webmanifest",
                     "/icon", "/icon.png", "/icon1.svg", "/apple-icon.png", "/og", "/og/post-1",
                     "/opengraph-image", "/blog/post/opengraph-image-abc12", "/twitter-image.png"):
            self.assertTrue(self._bypassed(path), path)

    def test_bypass_rule_does_not_open_ordinary_pages(self):
        # Security review 2026-11-29: unanchored prefixes let pages inherit the bypass.
        for path in ("/", "/iconic-design", "/og-story", "/ogre", "/manifesto", "/favicon-gallery",
                     "/sitemap-page", "/products.xml.html", "/api/mcpx", "/api/hooksmith", "/blog/post",
                     "/api/data", "/robots.txt.bak", "/opengraph-images/gallery"):
            self.assertFalse(self._bypassed(path), path)

    def test_search_crawler_bypass_needs_its_network_not_just_the_user_agent(self):
        groups = fw.bypass_rule()["conditionGroup"]
        ua_groups = [g for g in groups if any(c["type"] == "user_agent" for c in g["conditions"])]
        self.assertEqual(len(ua_groups), 1)
        types = {c["type"]: c["value"] for c in ua_groups[0]["conditions"]}
        self.assertEqual(types, {"user_agent": "Applebot", "ip_address": "17.0.0.0/8"})
        values = [c["value"] for g in groups for c in g["conditions"]]
        self.assertNotIn("Diffbot", values)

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


class PlanTest(unittest.TestCase):
    def test_new_project_adds_rules_and_sets_managed_rulesets(self):
        cmds = fw.build_plan("site-a", existing=set())
        adds = [c for c in cmds if c[:3] == ["firewall", "rules", "add"]]
        self.assertEqual(len(adds), 2)
        joined = [" ".join(c) for c in cmds]
        self.assertTrue(any("ai-bots --category ai-crawlers --action deny" in j for j in joined))
        self.assertTrue(any("ai-bots --category ai-assistants --action allow" in j for j in joined))
        self.assertTrue(all("--project" in c and "site-a" in c for c in cmds))

    def test_existing_rules_are_updated_not_duplicated(self):
        cmds = fw.build_plan("site-a", existing={"allow-machine-paths", "rate-limit-pages"})
        self.assertFalse([c for c in cmds if c[:3] == ["firewall", "rules", "add"]])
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
        self.assertFalse([c for c in cmds if c[:3] == ["firewall", "rules", "add"]])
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
            backup = json.loads((Path(d) / "site-a.json").read_text())
            self.assertEqual(backup["rules"][0]["name"], "allow-machine-paths")
        self.assertEqual(result["status"], "published")
        confirm = cli.calls[-1]
        self.assertEqual(confirm[:2], ["firewall", "publish"])
        self.assertIn("ab12cd", confirm)
        self.assertEqual(confirm[confirm.index("--confirm-name") + 1], "site-a")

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
        statuses = {fw.TRAINING_UA: 403, fw.SPOOFED_UA: 403, fw.SEARCH_UA: 200, fw.BROWSER_UA: 200}
        self.assertEqual(fw.check_host("x.example", lambda host, ua: statuses[ua])["verdict"], "ok")
        statuses[fw.TRAINING_UA] = 200
        self.assertEqual(fw.check_host("x.example", lambda host, ua: statuses[ua])["verdict"], "ai-crawler-open")
        statuses[fw.TRAINING_UA] = 403
        statuses[fw.SPOOFED_UA] = 200
        self.assertEqual(fw.check_host("x.example", lambda host, ua: statuses[ua])["verdict"], "spoofable-bypass")
        statuses[fw.SPOOFED_UA] = 403
        statuses[fw.SEARCH_UA] = 403
        self.assertEqual(fw.check_host("x.example", lambda host, ua: statuses[ua])["verdict"], "search-blocked")


if __name__ == "__main__":
    unittest.main()
