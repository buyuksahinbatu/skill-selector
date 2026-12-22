from __future__ import annotations

import json
from unittest.mock import patch

from corpus_gen import generate_corpus
from helpers import SelectorCase, write_skill
from test_hooks import LONG_SCRIPT_PATH, TURKISH_PROMPT


class HostSearchTests(SelectorCase):
    def copies(self):
        # Diverged copies: identical copies are collapsed by discovery before search sees them.
        write_skill(self.root, "shared", "quartz checklist")
        write_skill(self.home / ".codex/skills", "shared", "quartz " * 8)
        write_skill(self.home / ".gemini/config/skills", "shared", "quartz quartz")
        write_skill(self.root, "alpha", "", "quartz")
        return self.s.build_index(self.env)

    def test_host_copy_is_shown_and_others_stay_in_also(self):
        index = self.copies()
        expected = {None: ("codex-user", ["claude-user", "antigravity-user"]),
                    "codex": ("codex-user", ["claude-user", "antigravity-user"]),
                    "claude": ("claude-user", ["codex-user", "antigravity-user"]),
                    "antigravity": ("antigravity-user", ["claude-user", "codex-user"])}
        best = self.s.search(index, "quartz", top=1)[0]["score"]
        for host, (source, also) in expected.items():
            with self.subTest(host=host):
                first = self.s.search(index, "quartz", host=host)[0]
                self.assertEqual((first["name"], first["source"], first["also"]), ("shared", source, also))
                self.assertEqual(first["score"], best)

    def test_installed_copy_comes_before_project_copy_for_every_host(self):
        write_skill(self.root, "shared", "quartz quartz quartz")
        write_skill(self.cwd / ".agents/skills", "shared", "quartz")
        index = self.s.with_project_skills(self.env, self.s.build_index(self.env))
        for host in ("claude", "codex", "antigravity"):
            with self.subTest(host=host):
                first = self.s.search(index, "quartz", host=host)[0]
                self.assertEqual((first["source"], first["also"]), ("claude-user", ["project"]))

    def test_host_family_order_then_priority_then_score(self):
        write_skill(self.home / ".agents/skills", "shared", "quartz quartz quartz")
        write_skill(self.env.codex_home / "plugins/cache/m/p/1/skills", "shared", "quartz")
        write_skill(self.home / ".gemini/skills", "shared", "quartz quartz")
        index = self.s.build_index(self.env)
        cases = {"codex": "codex-plugin:m/p", "antigravity": "gemini-user", "claude": "agents-user"}
        for host, source in cases.items():
            with self.subTest(host=host):
                self.assertEqual(self.s.search(index, "quartz", host=host)[0]["source"], source)

    def test_group_rank_uses_best_copy(self):
        write_skill(self.root, "shared", "quartz notes and other words to dilute the match")
        write_skill(self.home / ".codex/skills", "shared", "quartz quartz quartz quartz")
        write_skill(self.root, "middle", "quartz quartz")
        index = self.s.build_index(self.env)
        names = [r["name"] for r in self.s.search(index, "quartz", host="claude")]
        self.assertEqual(names, [r["name"] for r in self.s.search(index, "quartz")])
        self.assertEqual(names[0], "shared")
        self.assertEqual(self.s.search(index, "quartz", host="claude")[0]["source"], "claude-user")

    def test_group_is_strong_when_any_copy_is(self):
        generate_corpus(self.root, n=40)
        write_skill(self.root, "shared", "general helper", "zephyr ledger")
        write_skill(self.home / ".codex/skills", "shared", "Reconcile zephyr ledger exports")
        index = self.s.build_index(self.env)
        result = self.s.search(index, "zephyr ledger", host="claude")[0]
        self.assertEqual((result["name"], result["source"], result["strong"]),
                         ("shared", "claude-user", True))

    def test_cli_search_with_host(self):
        self.copies()
        code, text = self.cli("search", "quartz", "--host", "antigravity", "--json")
        self.assertEqual(code, 0)
        row = json.loads(text)[0]
        self.assertEqual((row["source"], row["also"]), ("antigravity-user", ["claude-user", "codex-user"]))

    def test_hook_suggestion_uses_host_copy(self):
        generate_corpus(self.root, n=60)
        for root in (self.root, self.home / ".gemini/config/skills"):
            description = "Calibrate quartz oscillator drift " + root.parent.name
            write_skill(root, "quartz-oscillator-calibration", description)
        self.assertTrue(self.s.save_index(self.env, self.s.build_index(self.env)))
        prompt = "calibrate the quartz oscillator drift"
        for host, folder in (("claude", ".claude/skills"), ("antigravity", ".gemini/config/skills")):
            with self.subTest(host=host):
                context = self.s.hook_user_prompt(self.env, {"prompt": prompt}, host=host)
                line, = [line for line in context.splitlines() if line.startswith("1.")]
                self.assertIn(str(self.home / folder / "quartz-oscillator-calibration/SKILL.md"), line)

    def test_hint_commands_carry_the_host(self):
        generate_corpus(self.root, n=300)
        write_skill(self.root, "zephyr-ledger-reconciler", "Reconcile Zephyr ledger exports")
        self.assertTrue(self.s.save_index(self.env, self.s.build_index(self.env)))
        for path in (LONG_SCRIPT_PATH, "/" + "x" * 120):
            for host in ("claude", "codex", "antigravity"):
                with self.subTest(path=len(path), host=host), \
                        patch.object(self.s, "_raw_script_path", return_value=path):
                    start = self.s.hook_session_start(self.env, {}, host=host)
                    self.assertIn("search '<3-6 English keywords>' --host %s (" % host, start)
                    self.assertIn("When a task needs specialized know-how", start)
                    self.assertLessEqual(self.s._length_without_script_path(start), self.s.SESSION_MAX_CHARS)
                    reminder = self.s.hook_user_prompt(self.env, {"prompt": TURKISH_PROMPT}, host=host)
                    command = "search '<3-6 English keywords for the task>' --host %s and" % host
                    self.assertIn(command, reminder)
                    self.assertIn("This prompt is not in English", reminder)
                    self.assertNotIn("zephyr-ledger-reconciler", reminder)
                    # Round 5: the reminder is one line, so its own cap is the one that matters.
                    self.assertEqual(len(reminder.splitlines()), 1)
                    length = self.s._length_without_script_path(reminder)
                    self.assertLessEqual(length, self.s.REMINDER_MAX_CHARS)

    def test_hints_without_host_are_unchanged(self):
        generate_corpus(self.root, n=300)
        self.assertTrue(self.s.save_index(self.env, self.s.build_index(self.env)))
        self.assertNotIn("--host", self.s.hook_session_start(self.env, {}))
        self.assertNotIn("--host", self.s.hook_user_prompt(self.env, {"prompt": TURKISH_PROMPT}))
