from __future__ import annotations

import json
from unittest.mock import patch

from corpus_gen import TARGETS, generate_corpus, write_targets
from helpers import SelectorCase, write_skill
from test_hooks import SUGGESTION_PREFIX, TURKISH_PROMPT
from test_sessions import EIGHT_WORDS, SEVEN_WORDS

REMINDER = "[skill-selector] Before any other tool call"
MATCH_HEADER = "Matches from the few recognisable words"
PAIR = (("zephyr-alpha", "zephyr alpha ledger tool"), ("zephyr-beta", "zephyr beta ledger tool"))


class PromptPolicyTests(SelectorCase):
    def prepare(self, skills=(), n=300):
        for name, description in skills:
            write_skill(self.root, name, description)
        generate_corpus(self.root, n=n)
        write_targets(self.root)
        self.assertTrue(self.s.save_index(self.env, self.s.build_index(self.env)))

    def config(self, **values):
        (self.state / "config.json").write_text(json.dumps(values))

    def ask(self, prompt, session=None):
        payload = {"prompt": prompt}
        if session is not None:
            payload["session_id"] = session
        return self.s.hook_user_prompt(self.env, payload)

    def names(self, context):
        return [line.split()[1] for line in (context or "").splitlines() if line[:1].isdigit()]

    def sessions(self):
        folder = self.state / "sessions"
        return sorted(folder.iterdir()) if folder.exists() else []

    # 1. Prompt cleaning

    def test_clean_prompt_removes_urls_paths_and_paste_markers(self):
        cases = {
            "see https://github.com/acme/repo/pull/7 now": "see now",
            "open http://x.io": "open",
            "fix /Users/zed/app/main.py and ./src/a/b.py and ~/notes/todo.md": "fix and and",
            "keep /help ~/notes ./a and a/b": "keep /help ~/notes ./a and a/b",
            "[Pasted text #2 +40 lines] summarize it [Pasted text #13 +2 lines]": "summarize it",
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(" ".join(self.s._clean_prompt(raw).split()), expected)

    def test_words_inside_urls_paths_and_paste_markers_do_not_match(self):
        self.prepare([("library-preferences", "Edit library preferences"),
                      ("pasted-text-lines", "Count pasted text lines"),
                      ("zephyr-ledger", "Zephyr ledger tool")])
        cases = [("open /Users/zed/library/preferences/app.plist and fix it",
                  "open the library preferences and fix it", "library-preferences"),
                 ("[Pasted text #3 +12 lines] summarize this for me please",
                  "summarize the pasted text lines for me please", "pasted-text-lines"),
                 ("check https://zephyr.example.com/ledger and the logs",
                  "check the zephyr ledger and the logs", "zephyr-ledger")]
        for noisy, plain, name in cases:
            with self.subTest(name=name):
                self.assertEqual(self.names(self.ask(plain))[:1], [name])
                self.assertIsNone(self.ask(noisy))

    def test_prompt_of_only_noise_is_silent_and_not_counted(self):
        self.prepare()
        for prompt in ("https://github.com/acme/repo", "~/notes/a.md ./src/b/c.py",
                       "[Pasted text #1 +3 lines]", "http://a.io [Pasted text #2 +9 lines] ~/x/y"):
            with self.subTest(prompt=prompt):
                self.assertIsNone(self.ask(prompt, session="noise"))
        self.assertEqual(self.sessions(), [])
        self.assertIsNone(self.ask("see https://github.com/acme/repo", session="noise"))
        self.assertIsNone(self.ask("hello there", session="noise"))
        state, = [json.loads(path.read_text()) for path in self.sessions()]
        self.assertEqual(state["turns"], 2)

    def test_eight_word_rule_counts_cleaned_words(self):
        self.prepare()
        self.assertIsNone(self.ask("fix it", session="s1"))
        self.assertIsNone(self.ask(SEVEN_WORDS + " https://example.com/a", session="s1"))
        self.assertTrue(self.ask(EIGHT_WORDS + " https://example.com/a", session="s1").startswith(REMINDER))

    # 2. Machine messages

    def test_machine_messages_are_skipped_and_not_counted(self):
        self.prepare(PAIR)
        self.assertEqual(self.names(self.ask("use zephyr alpha now")), ["zephyr-alpha"])
        for prompt in ("<task-notification>use zephyr alpha now</task-notification>",
                       "   <system>use zephyr alpha now</system>", "!use zephyr alpha now"):
            with self.subTest(prompt=prompt):
                self.assertIsNone(self.ask(prompt, session="machine"))
        self.assertEqual(self.sessions(), [])

    def test_skip_check_runs_before_cleaning(self):
        self.prepare(PAIR)
        self.assertIsNone(self.ask("/Users/zed/notes/a.md use zephyr alpha now", session="order"))
        self.assertEqual(self.sessions(), [])
        prompts = ("~/notes/a.md use zephyr alpha now", "https://x.io/a use zephyr alpha now")
        for n, prompt in enumerate(prompts):
            with self.subTest(prompt=prompt):
                self.assertEqual(self.names(self.ask(prompt, session="order-%d" % n)), ["zephyr-alpha"])
        self.assertEqual([json.loads(p.read_text())["turns"] for p in self.sessions()], [1, 1])

    # 3. The named flag

    def test_named_flag(self):
        self.prepare(PAIR + (("quartz", "oscillator"), ("build", "assemble artefacts")))
        index = self.s.load_index(self.env)

        def flags(query, host=None):
            results = self.s.search(index, query, top=1000, host=host)
            return {r["name"]: (r["named"], r["strong"]) for r in results}

        self.assertEqual(flags("use zephyr alpha now")["zephyr-alpha"], (True, True))
        self.assertEqual(flags("use zephyr alpha now")["zephyr-beta"], (False, False))
        self.assertEqual(flags("zephyr ledger beta")["zephyr-alpha"], (False, True))
        self.assertEqual(flags("zephyr ledger beta", host="claude")["zephyr-beta"], (True, True))
        self.assertEqual(flags("quartz oscillator drift")["quartz"], (True, True))
        self.assertFalse(flags("build the app now")["build"][0])

    # 4. Tier policy

    def test_non_english_strong_match_without_name_gets_no_suggestion(self):
        self.prepare([("claude-api", "Claude opus model api reference")])
        prompt = "claude opus modeliyle bu metni düzelt lütfen hemen"
        index = self.s.load_index(self.env)
        self.assertTrue(self.s.is_non_english(index, prompt))
        result = self.s.search(index, prompt)[0]
        self.assertEqual((result["name"], result["strong"], result["named"]), ("claude-api", True, False))
        context = self.ask(prompt, session="s1")
        self.assertTrue(context.startswith(REMINDER))
        self.assertNotIn(MATCH_HEADER, context)
        self.assertNotIn("claude-api", context)
        self.assertIsNone(self.ask(prompt + " ve sonra kontrol et", session="s1"))

    def test_non_english_prompt_lists_named_results_only(self):
        self.prepare(PAIR)
        prompt = "zephyr alpha için ledger raporunu hazırla lütfen"
        index = self.s.load_index(self.env)
        self.assertTrue(self.s.is_non_english(index, prompt))
        results = {r["name"]: r for r in self.s.search(index, prompt)}
        self.assertTrue(results["zephyr-beta"]["strong"])
        context = self.ask(prompt)
        self.assertTrue(context.startswith(SUGGESTION_PREFIX))
        self.assertEqual(self.names(context), ["zephyr-alpha"])

    def test_withheld_reminder_prints_nothing(self):
        self.prepare()
        self.config(hook_candidates=True)
        self.assertTrue(self.ask(TURKISH_PROMPT, session="s1").startswith(REMINDER))
        with patch.object(self.s, "_candidate_suggestion", wraps=self.s._candidate_suggestion) as candidates:
            self.assertIsNone(self.ask(TURKISH_PROMPT, session="s1"))
            candidates.assert_not_called()

    def test_candidate_tier_is_opt_in_and_english_only(self):
        self.prepare([("quartz-" + kind, "Inspect quartz sensor data and review graded sample files.")
                      for kind in ("meter", "monitor", "probe")])
        prompt = "review quartz data files"
        self.assertIsNone(self.ask(prompt))
        self.assertEqual(self.s.load_config(self.env)["hook_candidates"], False)
        self.config(hook_candidates=True)
        self.assertIn("(candidates)", self.ask(prompt))
        with patch.object(self.s, "_candidate_suggestion", wraps=self.s._candidate_suggestion) as candidates:
            self.assertTrue(self.ask("quartz ölçüm çıktılarını tabloda birleştir").startswith(REMINDER))
            candidates.assert_not_called()

    def test_english_prompts_keep_strong_suggestions(self):
        self.prepare(PAIR)
        context = self.ask(TARGETS[0][2])
        self.assertEqual(self.names(context), ["quartz-invoice-reconciler"])
        self.assertEqual(self.names(self.ask("zephyr ledger beta report")), ["zephyr-beta", "zephyr-alpha"])

    def test_reminder_lines_list_named_results_only(self):
        rows = [{"name": name, "named": named, "description": text, "path": "/p/%s/SKILL.md" % name}
                for name, named, text in (("plain-match", False, "x"), ("named-match", True, "y"))]
        printed = []
        context = self.s._prompt_reminder(rows, printed=printed)
        self.assertEqual(context.splitlines()[2:], ['1. named-match — "y" — /p/named-match/SKILL.md'])
        self.assertEqual(printed, ["named-match"])
        self.assertNotIn(MATCH_HEADER, self.s._prompt_reminder(rows[:1]))
        self.assertNotIn(MATCH_HEADER, self.s._prompt_reminder(rows, shown={"named-match"}))
