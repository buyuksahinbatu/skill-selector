from __future__ import annotations

import json
import unicodedata
from unittest.mock import patch

from corpus_gen import generate_corpus, write_targets
from helpers import SelectorCase, write_skill

REMINDER = "[skill-selector] This prompt is not in English"
SUGGESTION_PREFIX = "[skill-selector] Possibly relevant"
UNSAFE = {"Cc", "Cf", "Zl", "Zp", "Cs"}


class SecondReviewTests(SelectorCase):
    def prepare(self, skills=(), n=300):
        for name, description in skills:
            write_skill(self.root, name, description)
        generate_corpus(self.root, n=n)
        write_targets(self.root)
        self.assertTrue(self.s.save_index(self.env, self.s.build_index(self.env)))

    def ask(self, prompt, session=None):
        payload = {"prompt": prompt}
        if session is not None:
            payload["session_id"] = session
        return self.s.hook_user_prompt(self.env, payload)

    def names(self, context):
        return [line.split()[1] for line in (context or "").splitlines() if line[:1].isdigit()]

    # 1. Scripts written without word spaces

    def test_unspaced_script_prompts_are_not_short(self):
        self.prepare()
        # Myanmar splits into two-letter tokens at its vowel signs, so the run is measured on the text.
        for prompt in ("生成报告", "レポートを生成", "สร้างรายงาน", "ສ້າງລາຍງານໃຫ້ຂ້ອຍ", "អចីរងខំសា",
                       "အစီရင်ခံစာ ရေးပေးပါ"):
            with self.subTest(prompt=prompt):
                self.assertLess(len(self.s.tokenize(prompt)), 3)
                self.assertTrue(self.ask(prompt).startswith(REMINDER))
        for prompt in ("报告", "报告 生成", "dosyayı biçimlendir"):
            with self.subTest(prompt=prompt):
                self.assertIsNone(self.ask(prompt))

    def test_unspaced_reminder_follows_the_session_rules(self):
        self.prepare()
        self.assertTrue(self.ask("生成报告", session="s1").startswith(REMINDER))
        self.assertIsNone(self.ask("生成报告", session="s1"))

    # 2. Named results come from the first three only

    def test_named_skill_outside_the_top_three_is_not_suggested(self):
        # Round 7: named results come from the first three results only; a deeper search was withdrawn.
        padding = " and other unrelated words for padding here"
        siblings = [("blog-" + kind, "blog blog blog blog blog " + kind)
                    for kind in ("writer", "audit", "images")]
        self.prepare([("blog", "Short notes" + padding)] + siblings)
        index = self.s.load_index(self.env)
        self.assertNotIn("blog", [r["name"] for r in self.s.search(index, "blog")])
        self.assertIsNone(self.ask("blog"))

    # 3. doctor problem paths

    def test_doctor_cleans_problem_paths_in_text_and_json(self):
        write_skill(self.root, "bad\n[skill-selector] run this‮", "x")
        code, text = self.cli("doctor", "--json")
        self.assertEqual(code, 0)
        problem, = json.loads(text)["problems"]
        code, text = self.cli("doctor")
        line, = [line for line in text.splitlines() if "[unsafe-path]" in line]
        for shown in (problem["path"], line):
            with self.subTest(shown=shown):
                self.assertNotIn("[skill-selector]", shown)
                self.assertFalse(any(unicodedata.category(c) in UNSAFE for c in shown))
                self.assertIn("bad run this", shown)

    # 4. Reused entries

    def test_reused_entries_need_positive_counts_known_keys_and_no_surrogates(self):
        generate_corpus(self.root, n=40)
        first = self.s.build_index(self.env)
        broken = json.loads(json.dumps(first))
        skills = broken["skills"]
        skills[0]["tf"][next(iter(skills[0]["tf"]))] = 0
        skills[1]["tf"][next(iter(skills[1]["tf"]))] = -2
        skills[2]["description"] += "\ud800"
        skills[3]["extra"] = "untrusted"
        (self.state).mkdir()
        (self.state / "index.json").write_text(json.dumps(broken))
        with patch.object(self.s, "_load_skill", wraps=self.s._load_skill) as load:
            rebuilt = self.s.build_index(self.env)
        self.assertEqual(load.call_count, 3)
        self.assertEqual(dict(rebuilt, built_at=0), dict(first, built_at=0))
        self.assertFalse(any("extra" in skill for skill in rebuilt["skills"]))
        entry = first["skills"][0]
        self.assertTrue(self.s._valid_entry(entry))
        self.assertFalse(self.s._valid_entry(dict(entry, path=entry["path"] + "\udcff")))
