from __future__ import annotations

from contextlib import redirect_stderr
from io import StringIO
import json
from unittest.mock import patch

from corpus_gen import TARGETS, generate_corpus, write_targets
from helpers import SelectorCase, write_skill


SUGGESTION_PREFIX = "[skill-selector] Possibly relevant"
TURKISH_PROMPT = ("Zephyr defter dökümünü üç aylık tedarikçi ekstreleriyle mutabakat yapıp "
                  "tutmayan ödeme toplamlarını işaretle")


def agy_payload(**fields):
    payload = {"conversationId": "conv-1", "hookEventName": "PreInvocation", "workspacePaths": [],
               "transcriptPath": "/t/transcript.jsonl", "artifactDirectoryPath": "/t/artifacts",
               "modelName": "model", "invocationNum": 0, "initialNumSteps": 0}
    payload.update(fields)
    return payload


class HostDetectionTests(SelectorCase):
    def detect(self, payload=None, explicit=None):
        return self.s.detect_host(self.env, payload, explicit)

    def test_explicit_host_wins(self):
        for host in ("claude", "codex", "antigravity"):
            with self.subTest(host=host):
                self.assertEqual(self.detect({"conversationId": "c"}, host), host)

    def test_unknown_explicit_host_is_ignored(self):
        self.assertIsNone(self.detect({}, "vim"))
        self.assertEqual(self.detect({"conversationId": "c"}, "vim"), "antigravity")

    def test_antigravity_payload_keys(self):
        for key in ("hookEventName", "conversationId"):
            with self.subTest(key=key):
                payload = {key: "x", "transcript_path": "/u/.claude/projects/a.jsonl"}
                self.assertEqual(self.detect(payload), "antigravity")

    def test_script_location(self):
        tail = "skills/skill-selector/scripts/selector.py"
        cases = [(self.env.codex_home / "plugins/cache/m/skill-selector/1" / tail, "codex"),
                 (self.home / ".claude/plugins/cache/m/skill-selector/1" / tail, "claude"),
                 (self.home / ".gemini/config/plugins/skill-selector" / tail, "antigravity")]
        for path, host in cases:
            with self.subTest(host=host), patch.object(self.s, "_raw_script_path", return_value=str(path)):
                self.assertEqual(self.detect({"transcript_path": "/u/.codex/sessions/a.jsonl"}), host)
                self.assertEqual(self.detect(None), host)

    def test_sibling_folder_is_not_inside_host_home(self):
        path = str(self.home / ".claude-other/selector.py")
        with patch.object(self.s, "_raw_script_path", return_value=path):
            self.assertIsNone(self.detect({}))

    def test_transcript_path(self):
        self.assertEqual(self.detect({"transcript_path": "/u/.codex/sessions/a.jsonl"}), "codex")
        self.assertEqual(self.detect({"transcript_path": "/u/.claude/projects/a.jsonl"}), "claude")
        for payload in ({}, {"transcript_path": None}, {"transcript_path": 5}, {"transcript_path": "/u/a"}):
            with self.subTest(payload=payload):
                self.assertIsNone(self.detect(payload))
        self.assertIsNone(self.detect(None))


class HookIoTests(SelectorCase):
    def prepare(self, n=300):
        generate_corpus(self.root, n=n)
        write_targets(self.root)
        self.assertTrue(self.s.save_index(self.env, self.s.build_index(self.env)))

    def agy(self, event, payload, *extra):
        code, text = self.cli("hook", event, *extra, payload=payload if isinstance(payload, str)
                              else json.dumps(payload))
        self.assertEqual(code, 0)
        self.assertEqual(text.count("\n"), 1, text)
        return json.loads(text)

    def assert_inject(self, obj):
        self.assertEqual(set(obj), {"injectSteps"})
        step, = obj["injectSteps"]
        self.assertEqual(set(step), {"systemMessage"})
        self.assertEqual(set(step["systemMessage"]), {"systemMessage"})
        text = step["systemMessage"]["systemMessage"]
        self.assertIsInstance(text, str)
        return text

    def test_antigravity_session_start_injects_system_message(self):
        self.prepare(50)
        for extra in (("--host", "antigravity"), ()):
            with self.subTest(extra=extra):
                obj = self.agy("session-start", agy_payload(hookEventName="SessionStart"), *extra)
                text = self.assert_inject(obj)
                self.assertIn("70 skills indexed from 1 sources", text)

    def test_antigravity_prompt_suggestion(self):
        self.prepare()
        obj = self.agy("user-prompt", agy_payload(lastUserInput=TARGETS[0][2]), "--host", "antigravity")
        text = self.assert_inject(obj)
        self.assertTrue(text.startswith(SUGGESTION_PREFIX))
        self.assertIn("1. quartz-invoice-reconciler", text)

    def test_antigravity_later_invocations_skip_config_and_index(self):
        self.prepare()
        with patch.object(self.s, "load_config") as config, patch.object(self.s, "load_index") as index:
            for number in (1, 7):
                with self.subTest(number=number):
                    payload = agy_payload(lastUserInput=TARGETS[0][2], invocationNum=number)
                    self.assertEqual(self.agy("user-prompt", payload, "--host", "antigravity"), {})
            config.assert_not_called()
            index.assert_not_called()
        self.assertFalse((self.state / "sessions").exists())

    def test_antigravity_silence_is_an_empty_object(self):
        self.prepare()
        for prompt in ("hello there", "/" + TARGETS[0][2], "fix test page update"):
            with self.subTest(prompt=prompt):
                obj = self.agy("user-prompt", agy_payload(lastUserInput=prompt), "--host", "antigravity")
                self.assertEqual(obj, {})

    def test_antigravity_bad_input_and_errors_still_print_one_object(self):
        self.prepare(50)
        for payload in ("", "not json", "[]", '{"lastUserInput": 5}'):
            with self.subTest(payload=payload):
                self.assertEqual(self.agy("user-prompt", payload, "--host", "antigravity"), {})
        err = StringIO()
        with patch.object(self.s, "search", side_effect=RuntimeError), redirect_stderr(err):
            payload = agy_payload(lastUserInput=TARGETS[0][2])
            self.assertEqual(self.agy("user-prompt", payload, "--host", "antigravity"), {})
        with patch.object(self.s, "build_index", side_effect=RuntimeError), redirect_stderr(err):
            self.assertEqual(self.agy("session-start", agy_payload(), "--host", "antigravity"), {})
        self.assertEqual(err.getvalue(), "")

    def test_antigravity_detected_from_payload_without_flag(self):
        self.prepare()
        obj = self.agy("user-prompt", agy_payload(lastUserInput=TARGETS[0][2]))
        self.assertTrue(self.assert_inject(obj).startswith(SUGGESTION_PREFIX))

    def test_antigravity_script_location_prints_object_for_unparsable_input(self):
        plugin = self.home / ".gemini/config/plugins/skill-selector"
        path = str(plugin / "skills/skill-selector/scripts/selector.py")
        with patch.object(self.s, "_raw_script_path", return_value=path):
            self.assertEqual(self.agy("user-prompt", "not json"), {})

    def test_claude_and_codex_shapes_unchanged_with_flag(self):
        self.prepare()
        for host in ("claude", "codex", "vim"):
            with self.subTest(host=host):
                code, text = self.cli("hook", "user-prompt", "--host", host,
                                      payload=json.dumps({"prompt": TARGETS[0][2]}))
                hook = json.loads(text)["hookSpecificOutput"]
                self.assertEqual(hook["hookEventName"], "UserPromptSubmit")
                self.assertTrue(hook["additionalContext"].startswith(SUGGESTION_PREFIX))
                self.assertEqual(self.cli("hook", "user-prompt", "--host", host,
                                          payload='{"prompt": "hello"}'), (0, ""))

    def test_host_flag_forms(self):
        self.prepare()
        payload = json.dumps(agy_payload(lastUserInput=TARGETS[0][2]))
        for n, args in enumerate((("--host=antigravity",), ("--host", "antigravity"))):
            with self.subTest(args=args):
                fresh = json.dumps(agy_payload(lastUserInput=TARGETS[0][2], conversationId="flag-%d" % n))
                code, text = self.cli("hook", "user-prompt", *args, payload=fresh)
                self.assertIn("injectSteps", json.loads(text))
        for args in (("--host",), ("--bogus", "x"), ("extra",)):
            with self.subTest(args=args):
                self.assertEqual(self.cli("hook", "user-prompt", *args, payload=payload)[0], 0)

    def test_payload_cwd_is_used_for_the_run(self):
        generate_corpus(self.root, n=50)
        workspace = self.tmp / "workspace"
        write_skill(workspace / ".agents/skills", "zephyr-workspace-tool", "Only in the agent workspace.")
        original = self.env.cwd
        for cwd, expected in ((str(workspace), True), ("relative/dir", False),
                              (str(self.tmp / "missing"), False), (5, False)):
            with self.subTest(cwd=cwd):
                self.cli("hook", "session-start", payload=json.dumps({"cwd": cwd}))
                payload = json.dumps({"cwd": cwd, "prompt": "use the zephyr workspace tool"})
                self.assertEqual("zephyr-workspace-tool" in self.cli("hook", "user-prompt", payload=payload)[1], expected)
                # The saved index is shared by all projects.
                names = {s["name"] for s in self.s.load_index(self.env)["skills"]}
                self.assertNotIn("zephyr-workspace-tool", names)
                self.assertEqual(self.env.cwd, original)

    def test_prompt_and_last_user_input_keys(self):
        self.prepare()
        context = self.s.hook_user_prompt(self.env, {"lastUserInput": TARGETS[0][2]}, host="antigravity")
        self.assertTrue(context.startswith(SUGGESTION_PREFIX))
        context = self.s.hook_user_prompt(self.env, {"prompt": TARGETS[0][2]})
        self.assertTrue(context.startswith(SUGGESTION_PREFIX))

    def test_search_host_flag(self):
        write_skill(self.root, "quartz", "oscillator")
        for host in ("claude", "codex", "antigravity"):
            with self.subTest(host=host):
                code, text = self.cli("search", "oscillator", "--host", host, "--json")
                self.assertEqual((code, json.loads(text)[0]["name"]), (0, "quartz"))
        err = StringIO()
        with redirect_stderr(err), self.assertRaises(SystemExit) as raised:
            self.cli("search", "oscillator", "--host", "vim")
        self.assertEqual(raised.exception.code, 2)
