from __future__ import annotations

import json
from unittest.mock import patch

from corpus_gen import generate_corpus, write_targets
from helpers import SelectorCase, write_skill
from test_hooks import SUGGESTION_PREFIX, TURKISH_PROMPT

REMINDER = "[skill-selector] This prompt is not in English"
SKILLS = (("zephyr-alpha", "zephyr alpha ledger tool"), ("zephyr-beta", "zephyr beta ledger tool"),
          ("tide-gauge", "Track sol and high tide levels"))


class LanguageConfidenceTests(SelectorCase):
    def setUp(self):
        super().setUp()
        for name, description in SKILLS:
            write_skill(self.root, name, description)
        generate_corpus(self.root, n=300)
        write_targets(self.root)
        self.assertTrue(self.s.save_index(self.env, self.s.build_index(self.env)))
        self.index = self.s.load_index(self.env)

    def config(self, **values):
        (self.state / "config.json").write_text(json.dumps(values))

    def ask(self, prompt, session=None):
        payload = {"prompt": prompt}
        if session is not None:
            payload["session_id"] = session
        return self.s.hook_user_prompt(self.env, payload)

    def names(self, context):
        return [line.split()[1] for line in (context or "").splitlines() if line[:1].isdigit()]

    def test_three_classes(self):
        cases = {
            TURKISH_PROMPT: "non-english",
            "fix the zephyr ledger": "english",
            "zephyr ledger report": "english",
            "zephyr alpha ledger report review": "english",
            "zephyr alpha ledger report qux": "english",
            "zephyr alpha ledger qux": "uncertain",
            "zephyr alpha ledger qux quux": "uncertain",
            "zephyr ledger qux": "uncertain",
            "sol high olsun": "uncertain",
            "not zephyr ledger qux": "uncertain",
            "fix the café zephyr ledger": "uncertain",
            "sol için high tide": "uncertain",
        }
        for prompt, expected in cases.items():
            with self.subTest(prompt=prompt):
                self.assertEqual(self.s.prompt_language(self.index, prompt), expected)
        self.assertFalse(self.s.is_non_english(self.index, "sol high olsun"))

    def test_uncertain_prompt_ignores_rare_term_matches(self):
        cases = (("zephyr ledger qux", "zephyr-alpha"), ("sol high olsun", "tide-gauge"),
                 ("sol için high tide", "tide-gauge"))
        for prompt, name in cases:
            with self.subTest(prompt=prompt):
                results = self.s.search(self.index, prompt)
                first = next(r for r in results if r["name"] == name)
                self.assertEqual((first["strong"], first["named"]), (True, False))
                self.assertIsNone(self.ask(prompt))
        self.assertEqual(self.names(self.ask("zephyr ledger report")), ["zephyr-alpha", "zephyr-beta"])

    def test_uncertain_prompt_keeps_named_results(self):
        context = self.ask("zephyr alpha qux")
        self.assertTrue(context.startswith(SUGGESTION_PREFIX))
        self.assertEqual(self.names(context), ["zephyr-alpha"])

    def test_uncertain_prompt_gets_no_reminder_or_candidates(self):
        self.config(hook_candidates=True, reminder_limit=0)
        candidate = patch.object(self.s, "_candidate_suggestion", wraps=self.s._candidate_suggestion)
        with patch.object(self.s, "_prompt_reminder", wraps=self.s._prompt_reminder) as reminder, \
                candidate as candidates:
            for prompt in ("sol high olsun", "zephyr ledger qux", "zephyr ledger qux quux"):
                with self.subTest(prompt=prompt):
                    self.assertIsNone(self.ask(prompt, session="s1"))
            reminder.assert_not_called()
            candidates.assert_not_called()
        self.assertTrue(self.ask(TURKISH_PROMPT, session="s1").startswith(REMINDER))
