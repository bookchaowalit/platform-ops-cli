#!/usr/bin/env python3
"""Contract tests for the Vercel anti-scraping firewall rollout (anti-scraping plan S1/S3)."""

from __future__ import annotations

import importlib.util
import json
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
    def test_bypass_rule_keeps_machine_paths_and_search_crawlers(self):
        rule = fw.bypass_rule()
        self.assertEqual(rule["action"]["mitigate"]["action"], "bypass")
        values = [c["conditions"][0]["value"] for c in rule["conditionGroup"]]
        for path in ("/api/mcp", "/api/webhook", "/api/stripe", "/.well-known/", "/robots.txt", "/sitemap", ".xml"):
            self.assertIn(path, values)
        # Vercel's AI Crawlers ruleset also lists these search crawlers; they must keep access.
        self.assertIn("Applebot", values)
        self.assertIn("Diffbot", values)
        # Each group is one condition, so groups OR together.
        self.assertTrue(all(len(c["conditions"]) == 1 for c in rule["conditionGroup"]))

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
        statuses = {fw.TRAINING_UA: 403, fw.SEARCH_UA: 200, fw.BROWSER_UA: 200}
        self.assertEqual(fw.check_host("x.example", lambda host, ua: statuses[ua])["verdict"], "ok")
        statuses[fw.TRAINING_UA] = 200
        self.assertEqual(fw.check_host("x.example", lambda host, ua: statuses[ua])["verdict"], "ai-crawler-open")
        statuses[fw.TRAINING_UA] = 403
        statuses[fw.SEARCH_UA] = 403
        self.assertEqual(fw.check_host("x.example", lambda host, ua: statuses[ua])["verdict"], "search-blocked")


if __name__ == "__main__":
    unittest.main()
