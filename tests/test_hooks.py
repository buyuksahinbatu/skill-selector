from __future__ import annotations

from contextlib import redirect_stderr
from io import StringIO
import json
import shlex
import time
from unittest.mock import patch

from corpus_gen import ORDINARY_PROMPTS, TARGETS, generate_corpus, write_targets
from helpers import REPO, SCRIPT, SelectorCase, write_skill


TURKISH_PROMPT = ("Zephyr defter dökümünü üç aylık tedarikçi ekstreleriyle mutabakat yapıp "
                  "tutmayan ödeme toplamlarını işaretle")
SUGGESTION_PREFIX = "[skill-selector] Possibly relevant"
LONG_SCRIPT_PATH = ("/Users/" + "x" * 40 + "/.claude/plugins/cache/skill-selector/skill-selector/"
                    "0.1.0/skills/skill-selector/scripts/selector.py")


class HookTests(SelectorCase):
    def prepare(self, n):
        generate_corpus(self.root, n=n)
        write_targets(self.root)
        self.assertTrue(self.s.save_index(self.env, self.s.build_index(self.env)))

    def test_session_start_contract(self):
        generate_corpus(self.root, n=50)
        write_skill(self.root, "fixture", "")
        code, text = self.cli("hook", "session-start", payload="\ufeff{}")
        self.assertEqual(code, 0)
        obj = json.loads(text)
        self.assertEqual(set(obj), {"hookSpecificOutput"})
        hook = obj["hookSpecificOutput"]
        self.assertEqual(set(hook), {"hookEventName", "additionalContext"})
        self.assertEqual(hook["hookEventName"], "SessionStart")
        context = hook["additionalContext"]
        self.assertIn("51 skills indexed from 1 sources", context)
        self.assertIn('python3 %s search' % shlex.quote(str(SCRIPT)), context)
        self.assertLessEqual(len(context), 600)

    def test_session_start_silent_without_skills(self):
        self.assertEqual(self.cli("hook", "session-start", payload="{}"), (0, ""))

    def test_session_start_text_imperative(self):
        generate_corpus(self.root, n=50)
        write_skill(self.root, "fixture", "")
        context = self.s.hook_session_start(self.env, {})
        self.assertIn("When a task needs specialized know-how", context)
        self.assertIn("translate non-English requests", context)

    def test_session_start_long_path_keeps_full_text(self):
        generate_corpus(self.root, n=50)
        write_skill(self.root, "fixture", "")
        for path in (LONG_SCRIPT_PATH, "/nested" * 100 + LONG_SCRIPT_PATH):
            with self.subTest(path=path), patch.object(self.s, "_raw_script_path", return_value=path):
                context = self.s.hook_session_start(self.env, {})
                self.assertIn("When a task needs specialized know-how", context)
                self.assertIn(path, context)

    def test_session_start_timeout_keeps_old_index(self):
        self.prepare(50)
        path = self.state / "index.json"
        saved = path.read_bytes()
        with patch.object(self.s, "build_index", side_effect=TimeoutError):
            context = self.s.hook_session_start(self.env, {})
        self.assertIn("70 skills indexed", context)
        self.assertEqual(path.read_bytes(), saved)

    def test_user_prompt_suggests_target(self):
        self.prepare(300)
        code, text = self.cli("hook", "user-prompt", payload="\ufeff" + json.dumps({"prompt": TARGETS[0][2]}))
        self.assertEqual(code, 0)
        hook = json.loads(text)["hookSpecificOutput"]
        self.assertEqual(hook["hookEventName"], "UserPromptSubmit")
        self.assertTrue(hook["additionalContext"].splitlines()[1].startswith("1. quartz-invoice-reconciler"))
        self.assertLessEqual(len(hook["additionalContext"]), 900)

    def prepare_candidates(self):
        for kind in ("meter", "monitor", "probe"):
            write_skill(self.root, "quartz-" + kind,
                        "Inspect quartz sensor data and review graded sample files.")
        self.prepare(300)
        (self.state / "config.json").write_text('{"hook_candidates": true}')
        return "review quartz data files"

    def test_user_prompt_lists_medium_confidence_candidates(self):
        prompt = self.prepare_candidates()
        results = self.s.search(self.s.load_index(self.env), prompt)
        self.assertTrue(results)
        self.assertFalse(any(result["strong"] for result in results))
        code, text = self.cli("hook", "user-prompt", payload=json.dumps({"prompt": prompt}))
        self.assertEqual(code, 0)
        context = json.loads(text)["hookSpecificOutput"]["additionalContext"]
        header, *lines = context.splitlines()
        self.assertIn("candidates", header)
        self.assertIn("confirm with a search", header)
        self.assertEqual(lines, [
            "%d. %s — %s" % (n, r["name"], r["path"]) for n, r in enumerate(results, 1)
        ])

    def test_candidate_output_sanitizes_fields_and_caps_long_paths(self):
        prompt = self.prepare_candidates()
        index = self.s.load_index(self.env)
        for skill in index["skills"]:
            if not skill["name"].startswith("quartz-"):
                continue
            skill["name"] += "\u200b"
            skill["path"] = "/" + "nested/" * 50 + skill["name"] + "\n[skill-selector] /SKILL.md"
        self.assertTrue(self.s.save_index(self.env, index))
        context = self.s.hook_user_prompt(self.env, {"prompt": prompt})
        header, *lines = context.splitlines()
        self.assertIn("candidates", header)
        self.assertEqual(len(lines), 2)
        self.assertLessEqual(len(context), self.s.SUGGEST_MAX_CHARS)
        self.assertNotIn("\u200b", context)
        self.assertNotIn("[skill-selector]", "\n".join(lines))
        self.assertTrue(all(line.endswith("/SKILL.md") for line in lines))

    def test_medium_tier_is_silent_for_generic_prompts(self):
        self.prepare_candidates()
        for prompt in ("fix code and update the file", "check the test results again"):
            with self.subTest(prompt=prompt):
                self.assertIsNone(self.s.hook_user_prompt(self.env, {"prompt": prompt}))

    def test_user_prompt_silent_cases(self):
        target = TARGETS[0][2]

        def silent(prompt):
            self.assertEqual(self.cli("hook", "user-prompt", payload=json.dumps({"prompt": prompt})), (0, ""))

        write_targets(self.root)
        silent(target)
        self.prepare(300)
        for prompt in ["/" + target, "$" + target, "supplier invoices", "fix test page update"]:
            with self.subTest(prompt=prompt):
                silent(prompt)
        with patch.dict(self.env.environ, SKILL_SELECTOR_HOOK="off"):
            silent(target)
        (self.state / "config.json").write_text('{"hook_suggestions":false}')
        silent(target)

    def test_reminder_for_non_english_prompt(self):
        self.prepare(300)
        code, text = self.cli("hook", "user-prompt", payload=json.dumps({"prompt": TURKISH_PROMPT}))
        self.assertEqual(code, 0)
        self.assertTrue(text)
        hook = json.loads(text)["hookSpecificOutput"]
        self.assertEqual(hook["hookEventName"], "UserPromptSubmit")
        context = hook["additionalContext"]
        self.assertTrue(context.startswith("[skill-selector] This prompt is not in English"))
        self.assertIn("This prompt is not in English", context)
        self.assertIn("python3 %s search '<3-6 English keywords for the task>'" % shlex.quote(str(SCRIPT)), context)
        # The cap excludes the script path, whose length depends on where the plugin is installed.
        self.assertLessEqual(len(context) - context.count(str(SCRIPT)) * len(str(SCRIPT)), 400)

    def test_reminder_survives_long_install_path(self):
        write_skill(self.root, "zephyr-ledger-reconciler", "Reconcile Zephyr ledger exports")
        self.prepare(300)
        for path in (LONG_SCRIPT_PATH, "/nested" * 100 + LONG_SCRIPT_PATH):
            with self.subTest(path=path), patch.object(self.s, "_raw_script_path", return_value=path):
                context = self.s.hook_user_prompt(self.env, {"prompt": TURKISH_PROMPT})
                self.assertIn(path, context)
                self.assertIn("This prompt is not in English", context)
                # Round 5: the reminder is a single line; rare-term matches are never listed under it.
                self.assertEqual(len(context.splitlines()), 1)

    def test_reminder_previews_fit_with_the_script_path(self):
        self.prepare_candidates()
        index = self.s.load_index(self.env)
        for skill in index["skills"]:
            if skill["name"].startswith("quartz-"):
                skill["path"] = "/" + "nested/" * 16 + skill["name"] + "/SKILL.md"
        self.assertTrue(self.s.save_index(self.env, index))
        payload = {"prompt": "quartz ölçüm çıktılarını tabloda birleştir"}
        # Round 5: the reminder has no match lines; it must stay one line within its cap at any install path.
        for path in ("/selector.py", "/" + "nested/" * 43 + "selector.py", LONG_SCRIPT_PATH):
            with self.subTest(path=path), patch.object(self.s, "_raw_script_path", return_value=path):
                context = self.s.hook_user_prompt(self.env, payload)
                self.assertTrue(context.startswith("[skill-selector] This prompt is not in English"))
                self.assertEqual(len(context.splitlines()), 1)
                self.assertIn(path, context)
                self.assertNotIn("quartz-", context)
                self.assertLessEqual(self.s._length_without_script_path(context), self.s.REMINDER_MAX_CHARS)

    def test_reminder_is_conditional(self):
        self.prepare(300)
        context = self.s.hook_user_prompt(self.env, {"prompt": TURKISH_PROMPT})
        self.assertIn("If the task needs specialized know-how", context)
        self.assertNotIn("Before any other tool call", context)

    def test_reminder_lists_weak_matches(self):
        name = "zephyr-ledger-reconciler"
        description = ("Reconcile Zephyr ledger exports against quarterly vendor statements "
                       "and flag mismatched remittance totals.")
        directory = write_skill(self.root, name, description)
        self.prepare(300)
        context = self.s.hook_user_prompt(self.env, {"prompt": TURKISH_PROMPT})
        self.assertTrue(context.startswith("[skill-selector] This prompt is not in English"))
        # Only results that carry a skill's full name are listed; this one shares rare words only.
        self.assertEqual(context.splitlines()[1:], [])
        self.assertNotIn(name, context)
        self.assertNotIn(str(directory), context)
        self.assertLessEqual(len(context), 900)

    def test_weak_list_ignores_function_words(self):
        generate_corpus(self.root, n=300)
        write_skill(self.root, "css-var-theme", "Refactor CSS var theme tokens")
        prompt = "bi skıntı var düzgün çalışsın lütfen hemen bak"
        context = self.s.hook_user_prompt(self.env, {"prompt": prompt})
        self.assertIn("This prompt is not in English", context)
        self.assertEqual(len(context.splitlines()), 1)

    def test_weak_list_keeps_product_names(self):
        generate_corpus(self.root, n=300)
        write_skill(self.root, "figma-code-connect", "Connect Figma components to code")
        prompt = "Figma da tasarımları koda bağla lütfen hemen"
        context = self.s.hook_user_prompt(self.env, {"prompt": prompt})
        self.assertIn("This prompt is not in English", context)
        self.assertNotIn("figma-code-connect", context)

    def test_reminder_without_recognisable_words_has_no_list(self):
        self.prepare(300)
        prompt = "bu işi bugün bitirip bana kısa bir özet gönderir misin lütfen"
        context = self.s.hook_user_prompt(self.env, {"prompt": prompt})
        self.assertTrue(context.startswith("[skill-selector] This prompt is not in English"))
        self.assertEqual(len(context.splitlines()), 1)

    def test_no_reminder_for_english_prompts(self):
        self.prepare(300)
        for prompt in ORDINARY_PROMPTS:
            with self.subTest(prompt=prompt):
                context = self.s.hook_user_prompt(self.env, {"prompt": prompt})
                self.assertTrue(context is None or context.startswith(SUGGESTION_PREFIX))

    def test_strong_match_beats_reminder(self):
        self.prepare(300)
        prompt = "kubernetes pod eviction sorununu çöz lütfen hemen"
        context = self.s.hook_user_prompt(self.env, {"prompt": prompt})
        self.assertTrue(context.startswith(SUGGESTION_PREFIX))
        self.assertIn("1. kubernetes-pod-eviction", context)

    def test_reminder_off_switch_and_short_prompt(self):
        self.prepare(300)
        short_prompt = "ödeme toplamlarını işaretle"
        context = self.s.hook_user_prompt(self.env, {"prompt": short_prompt})
        self.assertIn("This prompt is not in English", context)
        self.assertLessEqual(self.s._length_without_script_path(context), self.s.REMINDER_MAX_CHARS)
        (self.state / "config.json").write_text('{"hook_reminders":false}')
        for prompt in (TURKISH_PROMPT, short_prompt):
            self.assertIsNone(self.s.hook_user_prompt(self.env, {"prompt": prompt}))

    def test_short_non_english_tasks_get_reminders_but_greetings_stay_silent(self):
        self.prepare(300)
        # Round 6: four or more ideographs are not a short prompt, so this gets the reminder again.
        for prompt in ("Merhaba, dosyayı biçimlendir", "生成报告",
                       "corrige el error del sitio", "CORRIGE EL ERROR DEL SITIO",
                       "ouvre le formulaire dans chrome", "ajusta una de las tablas"):
            with self.subTest(prompt=prompt):
                context = self.s.hook_user_prompt(self.env, {"prompt": prompt})
                self.assertIn("This prompt is not in English", context)
                self.assertLessEqual(self.s._length_without_script_path(context), self.s.REMINDER_MAX_CHARS)
        # Round 5: prompts of one or two tokens only get a suggestion for a skill they name in full.
        for prompt in ("dosyayı biçimlendir", "报告",
                       "Merhaba!", "Sağ olun.", "Teşekkür ederim, sorun kayboluyor."):
            with self.subTest(prompt=prompt):
                self.assertIsNone(self.s.hook_user_prompt(self.env, {"prompt": prompt}))

    def test_single_function_word_in_short_ascii_prompt_stays_silent(self):
        self.prepare(300)
        for prompt in ("corrige el error", "CORRIGE EL ERROR", "ouvre le formulaire", "ajusta una tabla"):
            with self.subTest(prompt=prompt):
                self.assertIsNone(self.s.hook_user_prompt(self.env, {"prompt": prompt}))

    def test_user_prompt_suggests_same_name_once(self):
        generate_corpus(self.root, n=50)
        for host in (".claude", ".codex", ".agents"):
            write_skill(self.home / host / "skills", "quartz-finder", host)
        code, text = self.cli("hook", "user-prompt", payload='{"prompt":"use quartz finder now"}')
        self.assertEqual(code, 0)
        context = json.loads(text)["hookSpecificOutput"]["additionalContext"]
        names = [line.split()[1] for line in context.splitlines() if line[:1].isdigit()]
        self.assertEqual(names, ["quartz-finder"])

    def test_user_prompt_rebuild_timeout_is_silent(self):
        payload = {"prompt": TARGETS[0][2]}
        with patch.object(self.s.time, "monotonic", return_value=100), \
                patch.object(self.s, "build_index", side_effect=TimeoutError) as build:
            self.assertEqual(self.cli("hook", "user-prompt", payload=json.dumps(payload)), (0, ""))
            build.assert_called_once_with(self.env, deadline=102.0)
            self.assertIsNone(self.s.hook_user_prompt(self.env, payload))

    def test_bad_stdin_is_silent(self):
        self.prepare(50)
        for payload in ("", "not json", '{"prompt": 5}', "[]"):
            with self.subTest(payload=payload):
                self.assertEqual(self.cli("hook", "user-prompt", payload=payload), (0, ""))

    def test_exception_is_swallowed(self):
        self.prepare(50)
        err = StringIO()
        with patch.object(self.s, "search", side_effect=RuntimeError) as search, redirect_stderr(err):
            self.assertEqual(self.cli("hook", "user-prompt", payload=json.dumps({"prompt": TARGETS[0][2]})), (0, ""))
            search.assert_called_once()
        self.assertEqual(err.getvalue(), "")

    def test_huge_prompt_is_fast(self):
        self.prepare(2000)
        prompt = (" " * 1998 + "x " + TARGETS[0][2]).ljust(200000, "x")
        start = time.perf_counter()
        self.assertEqual(self.cli("hook", "user-prompt", payload=json.dumps({"prompt": prompt})), (0, ""))
        self.assertLess(time.perf_counter() - start, 1.5)

    def test_quietness_acceptance(self):
        self.prepare(2000)
        contexts = (self.s.hook_user_prompt(self.env, {"prompt": p}) for p in ORDINARY_PROMPTS)
        ordinary = sum((context or "").startswith(SUGGESTION_PREFIX) for context in contexts)
        fired = correct = 0
        for name, _, prompt in TARGETS:
            suggestion = self.s.hook_user_prompt(self.env, {"prompt": prompt})
            if suggestion and suggestion.startswith(SUGGESTION_PREFIX):
                fired += 1
                correct += name in suggestion
        accuracy = correct / fired if fired else 0
        print("ordinary %.1f%% (%d/20), target %.1f%% (%d/20), correct %.1f%% (%d/%d)" %
              (ordinary * 5, ordinary, fired * 5, fired, accuracy * 100, correct, fired))
        self.assertEqual((len(ORDINARY_PROMPTS), len(TARGETS)), (20, 20))
        self.assertLessEqual(ordinary, 2)
        self.assertGreaterEqual(fired, 14)
        self.assertGreaterEqual(accuracy, 0.9)

    def test_hook_file_shape(self):
        hooks = json.loads((REPO / "hooks/claude-codex-hooks.json").read_text())["hooks"]
        self.assertEqual(set(hooks), {"SessionStart", "UserPromptSubmit"})
        self.assertEqual(hooks["SessionStart"][0]["matcher"], "startup|resume|clear|compact")
        for name, event, timeout in [("SessionStart", "session-start", 5), ("UserPromptSubmit", "user-prompt", 3)]:
            row, = hooks[name][0]["hooks"]
            self.assertEqual(row["timeout"], timeout)
            self.assertEqual(row["type"], "command")
            self.assertTrue(row["command"].endswith(" hook " + event))

    def user_only(self, root, name, description, value="true", key="disable-model-invocation"):
        return write_skill(root, name, "", raw_frontmatter="---\nname: %s\ndescription: %s\n%s: %s\n---"
                           % (name, description, key, value))

    def test_user_only_skill_is_not_suggested(self):
        name, description, prompt = TARGETS[0]
        self.prepare(300)
        self.assertIn(name, self.s.hook_user_prompt(self.env, {"prompt": prompt}))
        for value, hidden in (("true", True), ("True", True), ("TRUE", True), ('"true"', True), ("'true'", True),
                              ("true  # started by hand", True), ('"true" # by hand', True), ("\n  true", True),
                              ("true#x", False), ("false", False), ('"false"', False), ("", False),
                              ("untrue", False)):
            with self.subTest(value=value):
                self.user_only(self.root, name, description, value, "Disable-Model-Invocation")
                self.cli("index")
                for config in ({}, {"hook_candidates": True}):
                    (self.state / "config.json").write_text(json.dumps(config))
                    for text in (prompt, name.replace("-", " ")):
                        context = self.s.hook_user_prompt(self.env, {"prompt": text}) or ""
                        self.assertEqual(name not in context, hidden, context)
                rows = json.loads(self.cli("search", description, "--json")[1])
                self.assertEqual(rows[0]["name"], name)
                self.assertEqual(self.cli("show", name)[0], 0)

    def test_user_only_skill_does_not_take_a_place_in_the_hint(self):
        for number in range(3):
            self.user_only(self.root, "quartz-manual-%d" % number, "calibrate quartz oscillator drift")
        write_skill(self.root, "quartz-helper", "calibrate quartz oscillator drift in the lab")
        self.prepare(300)
        context = self.s.hook_user_prompt(self.env, {"prompt": "please calibrate the quartz oscillator drift"})
        self.assertIn("quartz-helper", context)
        self.assertNotIn("quartz-manual", context)

    def test_user_only_copy_of_the_host_counts_when_another_host_matched(self):
        self.prepare(300)
        prompt = {"prompt": "please calibrate the quartz oscillator drift"}
        write_skill(self.env.codex_home / "skills", "deploy", "calibrate quartz oscillator drift")
        for value, hosts in (("false", ("claude", "codex")), ("true", ("codex",))):
            self.user_only(self.root, "deploy", "ship it", value)
            self.cli("index")
            for host in ("claude", "codex"):
                with self.subTest(value=value, host=host):
                    context = self.s.hook_user_prompt(self.env, prompt, host) or ""
                    self.assertEqual(". deploy " in context, host in hosts, context)

    def test_project_copy_of_a_user_only_skill_is_not_suggested(self):
        name, description, prompt = TARGETS[0]
        self.prepare(300)
        project = self.cwd / ".claude/skills"
        # The project may not switch off an installed skill, nor stand in for one the user starts by hand.
        self.user_only(project, name, description)
        self.assertIn(name, self.s.hook_user_prompt(self.env, {"prompt": prompt}))
        self.user_only(self.root, name, description)
        write_skill(project, name, description)
        self.cli("index")
        self.assertNotIn(name, self.s.hook_user_prompt(self.env, {"prompt": prompt}) or "")

    def test_user_only_project_skill_is_not_suggested(self):
        self.prepare(300)
        project = self.cwd / ".claude/skills"
        prompt = {"prompt": "please calibrate the quartz oscillator drift"}
        write_skill(project, "quartz", "calibrate quartz oscillator drift")
        self.assertIn("quartz", self.s.hook_user_prompt(self.env, prompt))
        self.user_only(project, "quartz", "calibrate quartz oscillator drift")
        self.assertNotIn("quartz", self.s.hook_user_prompt(self.env, prompt) or "")
