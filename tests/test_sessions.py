from __future__ import annotations

import hashlib
import json
import os
import time
from unittest.mock import patch

from corpus_gen import TARGETS, generate_corpus, write_targets
from helpers import SelectorCase, write_skill
from test_hooks import SUGGESTION_PREFIX, TURKISH_PROMPT

REMINDER = "This prompt is not in English"
SEVEN_WORDS = "bu işi bugün bitirip bana özet gönder"
EIGHT_WORDS = "bu işi bugün bitirip bana kısa özet gönder"
DAY = 86400


class SessionTests(SelectorCase):
    def prepare(self, n=300):
        generate_corpus(self.root, n=n)
        write_targets(self.root)
        self.assertTrue(self.s.save_index(self.env, self.s.build_index(self.env)))

    def config(self, **values):
        self.state.mkdir(exist_ok=True)
        (self.state / "config.json").write_text(json.dumps(values))

    def ask(self, prompt, session="s1", host=None):
        payload = {"prompt": prompt}
        if session is not None:
            payload["session_id"] = session
        return self.s.hook_user_prompt(self.env, payload, host=host)

    def path(self, session="s1", host=None):
        digest = hashlib.sha256(("%s:%s" % (host or "-", session)).encode()).hexdigest()[:24]
        return self.state / "sessions" / (digest + ".json")

    def saved(self, session="s1", host=None):
        return json.loads(self.path(session, host).read_text())

    def test_state_file_name_and_content(self):
        self.prepare()
        prompt = TARGETS[0][2]
        for host in (None, "claude", "codex"):
            with self.subTest(host=host):
                self.assertTrue(self.ask(prompt, host=host).startswith(SUGGESTION_PREFIX))
                self.assertEqual(self.saved(host=host), {"v": 1, "turns": 1, "reminders": 0,
                                                         "shown": ["quartz-invoice-reconciler"]})
                self.assertNotIn("supplier", self.path(host=host).read_text())
        self.assertEqual(len(list((self.state / "sessions").iterdir())), 3)

    def test_turns_count_prompts_past_the_cheap_gates(self):
        self.prepare()
        for prompt in ("/" + TARGETS[0][2], "$" + TARGETS[0][2], "", "   ", "?!", 5, None):
            with self.subTest(prompt=prompt):
                self.assertIsNone(self.ask(prompt))
                self.assertFalse(self.path().exists())
        with patch.dict(self.env.environ, SKILL_SELECTOR_HOOK="off"):
            self.assertIsNone(self.ask(TARGETS[0][2]))
        self.assertFalse(self.path().exists())
        self.assertIsNone(self.ask("fix it"))
        self.assertIsNone(self.ask("hello there"))
        self.assertEqual(self.saved()["turns"], 2)

    def test_gated_prompts_do_not_touch_state(self):
        self.prepare()
        with patch.object(self.s, "_load_session", side_effect=AssertionError):
            for prompt in ("/x", "$x", "", 5):
                self.assertIsNone(self.ask(prompt))

    def test_without_session_id_nothing_is_remembered(self):
        self.prepare()
        for session in (None, "", 5):
            with self.subTest(session=session):
                for _ in range(2):
                    self.assertTrue(self.ask(TARGETS[0][2], session=session).startswith(SUGGESTION_PREFIX))
                    for prompt in (TURKISH_PROMPT, "ödeme toplamlarını işaretle"):
                        reply = self.ask(prompt, session=session)
                        self.assertTrue(reply.startswith("[skill-selector] " + REMINDER))
        self.assertFalse((self.state / "sessions").exists())

    def test_reminder_once_per_session_by_default(self):
        self.prepare()
        self.assertIn(REMINDER, self.ask(TURKISH_PROMPT))
        self.assertNotIn(REMINDER, self.ask(TURKISH_PROMPT) or "")
        self.assertIn(REMINDER, self.ask(TURKISH_PROMPT, session="s2"))
        self.assertEqual((self.saved()["reminders"], self.saved()["turns"]), (1, 2))

    def test_reminder_limit_config(self):
        self.prepare()
        for limit, expected in ((2, 2), (0, 4), ("2", 1), (-1, 1), (True, 1)):
            with self.subTest(limit=limit):
                self.config(reminder_limit=limit)
                session = "limit-%r" % (limit,)
                sent = sum(REMINDER in (self.ask(TURKISH_PROMPT, session=session) or "") for _ in range(4))
                self.assertEqual(sent, expected)

    def test_follow_up_reminder_needs_eight_words(self):
        self.prepare()
        self.assertIn(REMINDER, self.ask(SEVEN_WORDS, session="first"))
        self.assertIsNone(self.ask("fix it"))
        self.assertNotIn(REMINDER, self.ask(SEVEN_WORDS) or "")
        self.assertIn(REMINDER, self.ask(EIGHT_WORDS))

    def test_withheld_reminder_does_not_fall_through_to_candidates(self):
        self.prepare()
        self.ask(TURKISH_PROMPT)
        with patch.object(self.s, "_candidate_suggestion", wraps=self.s._candidate_suggestion) as candidates:
            self.assertIsNone(self.ask(TURKISH_PROMPT))
            candidates.assert_not_called()

    def test_suggested_skill_is_not_repeated(self):
        self.prepare()
        self.assertTrue(self.ask(TARGETS[0][2]).startswith(SUGGESTION_PREFIX))
        self.assertIsNone(self.ask(TARGETS[0][2]))
        self.assertTrue(self.ask(TARGETS[0][2], session="s2").startswith(SUGGESTION_PREFIX))
        self.assertEqual(self.saved()["turns"], 2)

    def test_partial_suggestion_keeps_new_names_only(self):
        for name in ("zephyr-alpha", "zephyr-beta"):
            write_skill(self.root, name, "%s ledger tool" % name.replace("-", " "))
        self.prepare()
        first = self.ask("use zephyr alpha now")
        self.assertEqual([line.split()[1] for line in first.splitlines() if line[:1].isdigit()],
                         ["zephyr-alpha"])
        second = self.ask("zephyr alpha beta ledger")
        numbered = [line for line in second.splitlines() if line[:1].isdigit()]
        self.assertTrue(numbered[0].startswith("1. zephyr-beta "))
        self.assertNotIn("zephyr-alpha", second)
        self.assertEqual(self.saved()["shown"], ["zephyr-alpha", "zephyr-beta"])

    def test_candidates_are_not_repeated(self):
        for kind in ("meter", "monitor", "probe"):
            write_skill(self.root, "quartz-" + kind,
                        "Inspect quartz sensor data and review graded sample files.")
        self.prepare()
        self.config(hook_candidates=True)
        self.assertIn("(candidates)", self.ask("review quartz data files"))
        self.assertIsNone(self.ask("review quartz data files"))
        self.assertEqual(sorted(self.saved()["shown"]), ["quartz-meter", "quartz-monitor", "quartz-probe"])

    def test_unlimited_reminders_record_no_shown_names(self):
        write_skill(self.root, "zephyr-ledger-reconciler", "Reconcile Zephyr ledger exports")
        self.prepare()
        self.config(reminder_limit=0)
        # Round 5: the reminder is one line and names no skill, so nothing is added to "shown".
        for _ in range(2):
            reply = self.ask(TURKISH_PROMPT)
            self.assertIn(REMINDER, reply)
            self.assertEqual(len(reply.splitlines()), 1)
        self.assertEqual((self.saved()["reminders"], self.saved()["shown"]), (2, []))

    def test_shown_keeps_the_newest_200_names(self):
        self.prepare()
        self.path().parent.mkdir(parents=True)
        old = ["old-%03d" % i for i in range(250)]
        self.path().write_text(json.dumps({"v": 1, "turns": 3, "reminders": 1, "shown": old}))
        self.ask(TARGETS[0][2])
        state = self.saved()
        self.assertEqual((state["turns"], state["reminders"], len(state["shown"])), (4, 1, 200))
        self.assertEqual(state["shown"][-2:], ["old-249", "quartz-invoice-reconciler"])

    def test_malformed_state_starts_fresh(self):
        self.prepare()
        self.path().parent.mkdir(parents=True)
        for text in ("{", "[]", '{"v": 2, "turns": 1, "reminders": 0, "shown": []}',
                     '{"v": 1, "turns": -1, "reminders": 0, "shown": []}',
                     '{"v": 1, "turns": 1, "reminders": 0, "shown": [5]}'):
            with self.subTest(text=text):
                self.path().write_text(text)
                self.assertTrue(self.ask(TARGETS[0][2]).startswith(SUGGESTION_PREFIX))
                self.assertEqual(self.saved()["turns"], 1)

    def test_unwritable_state_still_answers(self):
        self.prepare()
        (self.state / "sessions").write_text("not a directory")
        self.assertTrue(self.ask(TARGETS[0][2]).startswith(SUGGESTION_PREFIX))

    def test_antigravity_conversation_is_the_session(self):
        self.prepare()
        payload = {"lastUserInput": TARGETS[0][2], "conversationId": "c1", "invocationNum": 0}
        reply = self.s.hook_user_prompt(self.env, payload, host="antigravity")
        self.assertTrue(reply.startswith(SUGGESTION_PREFIX))
        later = dict(payload, invocationNum=2)
        self.assertIsNone(self.s.hook_user_prompt(self.env, later, host="antigravity"))
        self.assertEqual(self.saved("c1", "antigravity")["turns"], 1)

    def test_clear_and_compact_forget_the_session(self):
        self.prepare()
        for source in ("startup", "resume", "clear", "compact"):
            with self.subTest(source=source):
                self.ask(TARGETS[0][2])
                self.assertTrue(self.path().exists())
                self.cli("hook", "session-start", payload=json.dumps({"session_id": "s1", "source": source}))
                self.assertEqual(self.path().exists(), source in ("startup", "resume"))

    def test_session_start_prunes_week_old_files(self):
        self.prepare()
        folder = self.state / "sessions"
        folder.mkdir()
        old, fresh, stray = folder / "old.json", folder / "fresh.json", folder / "tmpabc"
        for path in (old, fresh, stray):
            path.write_text("{}")
        week = time.time() - 7 * DAY - 60
        for path in (old, stray):
            os.utime(path, (week, week))
        self.cli("hook", "session-start", payload="{}")
        self.assertEqual(sorted(p.name for p in folder.iterdir()), ["fresh.json"])

    def test_pruning_never_creates_the_folder_and_respects_its_deadline(self):
        self.prepare(50)
        self.cli("hook", "session-start", payload="{}")
        self.assertFalse((self.state / "sessions").exists())
        folder = self.state / "sessions"
        folder.mkdir()
        old = folder / "old.json"
        old.write_text("{}")
        week = time.time() - 8 * DAY
        os.utime(old, (week, week))
        self.s._prune_sessions(self.env, time.monotonic() - 1)
        self.assertTrue(old.exists())
        with patch.object(self.s, "build_index", side_effect=TimeoutError), \
                patch.object(self.s.time, "monotonic", side_effect=[0.0] + [99.0] * 50):
            self.cli("hook", "session-start", payload="{}")
        self.assertTrue(old.exists())

    def test_session_start_removes_stale_temporary_files(self):
        self.prepare(50)
        parked = self.state / "parked"
        parked.mkdir()
        outside = self.tmp / "tmpabcdefgh"
        outside.write_text('{"version":8')
        day_old = time.time() - 2 * DAY
        stale, kept = [], []
        for folder in (self.state, parked):
            for name, text in (("tmpabcd_123", '{"version":8,"skills":[{"na'), ("tmp00000000", "")):
                stale.append(folder / name)
                stale[-1].write_text(text)
            # Another name, another content, or a file that may still be in use.
            for name, text in (("tmpabc", "{"), ("tmpabcdefgh.json", '{"version":8'), ("tmpABCDEFGH", '{"version":8'),
                               ("tmpnotes_us", "my notes"), ("notes", "")):
                kept.append(folder / name)
                kept[-1].write_text(text)
            for path in folder.iterdir():
                if path.is_file():
                    os.utime(path, (day_old, day_old))
            fresh, link, directory = folder / "tmpfresh_00", folder / "tmplink_000", folder / "tmpfolder_0"
            fresh.write_text('{"version":8')
            hour_old = time.time() - 3600
            os.utime(fresh, (hour_old, hour_old))
            link.symlink_to(outside)
            os.utime(link, (day_old, day_old), follow_symlinks=False)
            directory.mkdir()
            os.utime(directory, (day_old, day_old))
            kept += [fresh, link, directory]
        os.utime(outside, (day_old, day_old))
        self.cli("hook", "session-start", payload="{}")
        self.assertEqual([p for p in stale if os.path.lexists(p)], [])
        self.assertEqual([p for p in kept + [outside] if not os.path.lexists(p)], [])

    def test_stale_temporary_files_are_not_followed_through_a_link(self):
        self.prepare(50)
        outside = self.tmp / "outside"
        outside.mkdir()
        path = outside / "tmpabcdefgh"
        path.write_text('{"version":1')
        os.utime(path, (time.time() - 2 * DAY,) * 2)
        (self.state / "parked").symlink_to(outside)
        self.cli("hook", "session-start", payload="{}")
        self.assertTrue(path.exists())

    def test_removing_temporary_files_never_raises(self):
        self.s._remove_temporary_files(self.env, time.monotonic() + 1)
        self.prepare(50)
        path = self.state / "tmpabcdefgh"
        path.write_text("")
        os.utime(path, (time.time() - 2 * DAY,) * 2)
        self.s._remove_temporary_files(self.env, time.monotonic() - 1)
        with patch.object(os, "unlink", side_effect=PermissionError):
            self.s._remove_temporary_files(self.env, time.monotonic() + 1)
        self.addCleanup(self.state.chmod, 0o700)
        self.state.chmod(0)
        self.s._remove_temporary_files(self.env, time.monotonic() + 1)
        self.state.chmod(0o700)
        self.assertTrue(path.exists())
        self.s._remove_temporary_files(self.env, time.monotonic() + 1)
        self.assertFalse(path.exists())

    def test_temporary_file_of_a_killed_write_is_recognized(self):
        self.prepare(50)
        for write in (lambda: self.s.save_index(self.env, self.s.build_index(self.env)),
                      # Edited by hand, a manifest can have its keys in another order.
                      lambda: self.s.save_manifest(self.env, {"entries": [], "version": 1})):
            # A killed process never reaches the clean-up in _write_json.
            with patch.object(os, "replace", side_effect=KeyboardInterrupt), \
                    patch.object(self.s.Path, "unlink"), self.assertRaises(KeyboardInterrupt):
                write()
        left = list(self.state.glob("tmp*")) + list(self.state.glob("parked/tmp*"))
        self.assertEqual(len(left), 2)
        for path in left:
            os.utime(path, (time.time() - 2 * DAY,) * 2)
        self.cli("hook", "session-start", payload="{}")
        self.assertEqual([p for p in left if p.exists()], [])
