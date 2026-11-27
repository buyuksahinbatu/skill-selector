from __future__ import annotations

import json

from helpers import SelectorCase, write_skill


class AuditTests(SelectorCase):
    def test_counts_host_sources_and_duplicate_names(self):
        write_skill(self.root, "mirror", "ü")
        shared = write_skill(self.home / ".agents/skills", "mirror", "ü")
        write_skill(self.home / ".agents/skills", "shared-only", "")
        codex_user = self.home / ".codex/skills"
        codex_user.mkdir(parents=True)
        (codex_user / "mirror").symlink_to(shared)

        claude_plugin = self.tmp / "claude-plugin"
        self.env.skill_dir = write_skill(claude_plugin / "skills", "skill-selector", "find")
        scripts = self.env.skill_dir / "scripts"
        scripts.mkdir()
        (scripts / "selector.py").touch()
        (self.home / ".claude/plugins").mkdir()
        (self.home / ".claude/plugins/installed_plugins.json").write_text(json.dumps({
            "plugins": {"test@market": [{"installPath": str(claude_plugin)}]},
        }))
        write_skill(self.home / ".codex/plugins/cache/market/test/1/skills", "codex-tool", "βeta")
        write_skill(self.cwd / ".agents/skills", "project-only", "excluded")
        write_skill(self.state / "parked/claude-user", "parked", "excluded")
        (self.state / "config.json").write_text('{"exclude_sources":["claude-user"]}')

        claude, codex = self.s.audit_report(self.env)["hosts"]
        self.assertEqual((claude["host"], claude["installed_skills"], claude["listing_bytes"]), ("claude", 2, 26))
        self.assertEqual((codex["host"], codex["installed_skills"], codex["listing_bytes"]), ("codex", 4, 42))
        self.assertEqual(claude["duplicates"], [])
        self.assertEqual(codex["duplicates"], [{"name": "mirror", "sources": ["codex-user", "agents-user"]}])
        code, output = self.cli("audit")
        self.assertEqual(code, 0)
        self.assertIn("Duplicate names across sources: 0", output)
        self.assertEqual(output.count("Duplicate names across sources: 1 (mirror)"), 1)
        discovered = {s["name"] for s in self.s.discover(self.env)[0]}
        self.assertNotIn("skill-selector", discovered)
        self.assertIn("shared-only", discovered)

    def test_estimate_applies_overrides_and_claude_description_cap(self):
        for root in (self.root, self.home / ".agents/skills"):
            write_skill(root, "large", "ş" * 2000)
            write_skill(root, "empty", "")
        self.state.mkdir()
        config = self.state / "config.json"
        config.write_text('{"listing_budget_chars":{"claude":1546,"codex":1546}}')
        code, output = self.cli("audit", "--json")
        self.assertEqual(code, 0)
        claude, codex = json.loads(output)["hosts"]
        for row, fit in ((claude, 1), (codex, 0)):
            self.assertEqual(row["estimates"], [{
                "assumption": "configured override",
                "estimated_listing_budget_chars": 1546,
                "estimated_descriptions_fit": fit,
            }])
        self.assertEqual([r["listing_bytes"] for r in (claude, codex)], [4010, 4010])
        self.assertEqual([r["skills_with_descriptions"] for r in (claude, codex)], [1, 1])
        code, output = self.cli("audit")
        self.assertEqual(code, 0)
        self.assertEqual(output.count("Estimated budget (configured override): 1,546 chars"), 2)
        self.assertNotIn("token context", output)
        self.assertIn("Claude Code: about 1 of 1 skill descriptions fit its listing budget (estimate)", output)

        config.write_text('{"listing_budget_chars":{"claude":0,"codex":true}}')
        claude, codex = self.s.audit_report(self.env)["hosts"]
        self.assertEqual(claude["estimates"][0]["estimated_descriptions_fit"], 0)
        self.assertEqual(codex["estimates"][0]["estimated_listing_budget_chars"], self.s.CODEX_LISTING_BUDGET_CHARS)
        self.assertEqual(codex["estimates"][0]["estimated_descriptions_fit"], 1)

    def test_cli_prints_estimates_without_writing_state(self):
        for i in range(6):
            write_skill(self.root, "tool-%d" % i, "a" * 1536)
        before = sorted(self.tmp.rglob("*"))
        code, output = self.cli("audit", "--json")
        self.assertEqual(code, 0)
        report = json.loads(output)
        self.assertEqual(report, self.s.audit_report(self.env))
        claude, codex = report["hosts"]
        self.assertEqual(claude["estimates"], [
            {"assumption": "200,000-token context", "estimated_listing_budget_chars": 8000,
             "estimated_descriptions_fit": 5},
            {"assumption": "1,000,000-token context", "estimated_listing_budget_chars": 40000,
             "estimated_descriptions_fit": 6},
        ])
        self.assertEqual(codex["estimates"], [
            {"assumption": "default Codex budget", "estimated_listing_budget_chars": 8000,
             "estimated_descriptions_fit": 0},
        ])
        code, output = self.cli("audit")
        self.assertEqual(code, 0)
        self.assertIn("Claude Code: 6 installed skills, 9,252 listing bytes", output)
        self.assertIn("Codex: 0 installed skills", output)
        self.assertIn("Estimated budget (200,000-token context): 8,000 chars, about 5 of 6 descriptions fit", output)
        self.assertIn("Estimated budget (1,000,000-token context): 40,000 chars, about 6 of 6 descriptions fit", output)
        self.assertIn("host's own warning is authoritative", output)
        self.assertEqual(report["headlines"], [
            "Claude Code: about 5 to 6 of 6 skill descriptions fit its listing budget, "
            "depending on context window (estimate)",
            "Codex: about 0 of 0 skill descriptions fit its listing budget (estimate)",
        ])
        self.assertEqual(output.splitlines()[-2:], report["headlines"])
        self.assertEqual(sorted(self.tmp.rglob("*")), before)
