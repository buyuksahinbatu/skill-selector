from __future__ import annotations

from io import StringIO
import json
import shlex
import unittest

from corpus_gen import TARGETS, generate_corpus, write_targets
from helpers import REPO, SelectorCase

PREFIX = "python3 skills/skill-selector/scripts/selector.py hook"
CONTRACT_HOOKS = {"skill-selector": {
    "SessionStart": [{"type": "command", "timeout": 5,
                      "command": PREFIX + " session-start --host antigravity"}],
    "PreInvocation": [{"type": "command", "timeout": 3,
                       "command": PREFIX + " user-prompt --host antigravity"}],
}}


class AntigravityHookFileTests(SelectorCase):
    def setUp(self):
        super().setUp()
        generate_corpus(self.root, n=50)
        write_targets(self.root)

    def run_command(self, command, payload):
        self.assertTrue(command.startswith(PREFIX + " "), command)
        argv = shlex.split(command)
        # Antigravity runs hook commands from the plugin root, so the script path is relative to it.
        self.assertTrue((REPO / argv[1]).is_file())
        stdout = StringIO()
        payload = dict({"workspacePaths": [str(self.cwd)], "transcriptPath": str(self.tmp / "t.jsonl"),
                        "artifactDirectoryPath": str(self.tmp / "artifacts"), "modelName": "model",
                        "cwd": str(self.cwd)}, **payload)
        code = self.s.main(argv[2:], env=self.env, stdin=StringIO(json.dumps(payload)), stdout=stdout)
        self.assertEqual(code, 0)
        text = stdout.getvalue()
        self.assertEqual(text.count("\n"), 1, text)
        return json.loads(text)

    def injected(self, obj):
        self.assertEqual(set(obj), {"injectSteps"})
        step, = obj["injectSteps"]
        self.assertEqual(list(step), ["systemMessage"])
        self.assertEqual(list(step["systemMessage"]), ["systemMessage"])
        return step["systemMessage"]["systemMessage"]

    def check(self, hooks):
        events = hooks["skill-selector"]
        self.assertEqual(set(events), {"SessionStart", "PreInvocation"})
        for name, rows in events.items():
            row, = rows
            self.assertEqual(row["type"], "command")
            command = row["command"]
            event = shlex.split(command)[3]
            with self.subTest(event=name):
                if event == "session-start":
                    obj = self.run_command(command, {"conversationId": "c-start", "hookEventName": name})
                    self.assertIn("70 skills indexed", self.injected(obj))
                else:
                    self.assertEqual(event, "user-prompt")
                    base = {"conversationId": "c-prompt", "hookEventName": name, "initialNumSteps": 0,
                            "lastUserInput": TARGETS[0][2]}
                    obj = self.run_command(command, dict(base, invocationNum=0))
                    text = self.injected(obj)
                    self.assertTrue(text.startswith("[skill-selector] Possibly relevant skills"))
                    self.assertIn("1. quartz-invoice-reconciler", text)
                    self.assertEqual(self.run_command(command, dict(base, invocationNum=1)), {})

    def test_contract_hook_commands(self):
        self.check(CONTRACT_HOOKS)

    @unittest.skipUnless((REPO / "hooks.json").is_file(), "root hooks.json is not in this checkout")
    def test_root_hooks_json(self):
        hooks = json.loads((REPO / "hooks.json").read_text(encoding="utf-8"))
        self.assertEqual(hooks, CONTRACT_HOOKS)
        self.check(hooks)
