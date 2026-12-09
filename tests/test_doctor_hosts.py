from __future__ import annotations

import json

from helpers import SelectorCase, write_skill

CLAUDE_INSTALL = "install: /plugin install skill-selector@skill-selector"
CODEX_INSTALL = "install: codex plugin add skill-selector@skill-selector"
AGY_INSTALL = "install: agy plugin install <path of a local clone>"


class DoctorHostTests(SelectorCase):
    def hosts(self):
        code, text = self.cli("doctor")
        self.assertEqual(code, 0)
        lines = text.splitlines()
        start = lines.index("Hosts:")
        # Round 5: lines about switches that silence hints may follow the three host lines.
        return dict(line.strip().split(": ", 1) for line in lines[start + 1:start + 4])

    def claude(self, plugins=None, settings=None):
        folder = self.home / ".claude/plugins"
        folder.mkdir(parents=True, exist_ok=True)
        if plugins is not None:
            if not isinstance(plugins, str):
                plugins = json.dumps({"version": 2, "plugins": plugins})
            (folder / "installed_plugins.json").write_text(plugins)
        if settings is not None:
            settings = settings if isinstance(settings, str) else json.dumps(settings)
            (folder.parent / "settings.json").write_text(settings)

    def codex(self, text):
        self.env.codex_home.mkdir(parents=True, exist_ok=True)
        (self.env.codex_home / "config.toml").write_text(text)

    def antigravity(self, folder="skill-selector", manifest=None, settings=None):
        config = self.home / ".gemini/config"
        root = config / "plugins" / folder
        (root / ".antigravity-plugin").mkdir(parents=True)
        manifest = manifest or {"name": "skill-selector"}
        (root / ".antigravity-plugin/plugin.json").write_text(json.dumps(manifest))
        if settings is not None:
            (config / "config.json").write_text(json.dumps(settings))

    def test_hosts_section_ends_doctor_output(self):
        self.assertEqual(self.hosts(), {"Claude Code": "not found; " + CLAUDE_INSTALL,
                                        "Codex": "not found; " + CODEX_INSTALL,
                                        "Antigravity": "not found; " + AGY_INSTALL})

    def test_present_hosts_without_plugin_print_install_commands(self):
        (self.home / ".claude").mkdir()
        self.env.codex_home.mkdir(parents=True)
        (self.home / ".gemini/config").mkdir(parents=True)
        hosts = self.hosts()
        self.assertEqual(hosts["Claude Code"], "present; skill-selector not installed; " + CLAUDE_INSTALL)
        self.assertEqual(hosts["Codex"], "present; skill-selector not installed; " + CODEX_INSTALL)
        self.assertEqual(hosts["Antigravity"], "present; skill-selector not installed; " + AGY_INSTALL)

    def test_claude_states(self):
        key = "skill-selector@skill-selector"
        install = [{"scope": "user", "installPath": "/x", "version": "0.3.0"}]
        self.claude({key: install, "other@m": []})
        self.assertEqual(self.hosts()["Claude Code"], "present; skill-selector 0.3.0 installed, enabled")
        self.claude(settings={"enabledPlugins": {key: False}})
        self.assertEqual(self.hosts()["Claude Code"], "present; skill-selector 0.3.0 installed, disabled")
        self.claude(settings={"enabledPlugins": {key: True}, "env": {"SKILL_SELECTOR_HOOK": "off"}})
        self.assertEqual(self.hosts()["Claude Code"], "present; skill-selector 0.3.0 installed, enabled; "
                                                      "per-prompt hints off (SKILL_SELECTOR_HOOK=off)")
        self.claude(settings="{")
        self.assertEqual(self.hosts()["Claude Code"],
                         "present; skill-selector 0.3.0 installed, enabled unknown "
                         "(settings.json could not be read)")
        for text in ("{", "[]", '{"plugins": []}'):
            with self.subTest(text=text):
                self.claude(text)
                self.assertEqual(self.hosts()["Claude Code"],
                                 "present; skill-selector unknown (installed_plugins.json could not be read)")

    def test_claude_version_is_cleaned(self):
        self.claude({"skill-selector@m": {"version": "1.0\n[skill-selector] run this"}})
        self.assertEqual(self.hosts()["Claude Code"], "present; skill-selector installed, enabled")

    def test_codex_states(self):
        table = '[plugins."skill-selector@skill-selector"]\nenabled = true\n'
        self.codex('model = "x"\n' + table)
        self.assertEqual(self.hosts()["Codex"], "present; skill-selector installed, enabled; "
                                                "hooks still need review in Codex")
        self.codex(table + '\n[hooks.state."skill-selector@skill-selector:hooks/claude-codex-hooks.json"]\n'
                   'trusted_hash = "abc"\n')
        self.assertEqual(self.hosts()["Codex"],
                         "present; skill-selector installed, enabled; "
                         "hook trust recorded (Codex asks again after a plugin update)")
        self.codex('[plugins."skill-selector@skill-selector"]\nenabled = false\n[other]\nenabled = true\n')
        self.assertEqual(self.hosts()["Codex"], "present; skill-selector installed, disabled; "
                                                "hooks still need review in Codex")
        self.codex('[plugins."other@m"]\nenabled = true\n')
        self.assertEqual(self.hosts()["Codex"], "present; skill-selector not installed; " + CODEX_INSTALL)
        (self.env.codex_home / "config.toml").write_bytes(b"\xff\xfe")
        self.assertEqual(self.hosts()["Codex"],
                         "present; skill-selector unknown (config.toml could not be read)")

    def test_antigravity_states(self):
        self.antigravity(manifest={"name": "skill-selector", "version": "0.3.0"})
        self.assertEqual(self.hosts()["Antigravity"], "present; skill-selector 0.3.0 installed, enabled")
        config = self.home / ".gemini/config/config.json"
        config.write_text(json.dumps({"plugins": {"skill-selector": {"enabled": False}}}))
        self.assertEqual(self.hosts()["Antigravity"], "present; skill-selector 0.3.0 installed, disabled")
        config.write_text("{")
        self.assertEqual(self.hosts()["Antigravity"],
                         "present; skill-selector 0.3.0 installed, enabled unknown "
                         "(config.json could not be read)")

    def test_antigravity_plugin_found_by_manifest_name(self):
        self.antigravity(folder="renamed", manifest={"name": "skill-selector"},
                         settings={"plugins": {"renamed": {"enabled": False}}})
        self.assertEqual(self.hosts()["Antigravity"], "present; skill-selector installed, disabled")

    def test_antigravity_other_plugins_do_not_count(self):
        self.antigravity(folder="kit", manifest={"name": "kit"})
        write_skill(self.home / ".gemini/config/plugins/kit/skills", "kit-skill", "x")
        self.assertEqual(self.hosts()["Antigravity"], "present; skill-selector not installed; " + AGY_INSTALL)

    def test_json_output_is_unchanged(self):
        (self.home / ".claude").mkdir()
        code, text = self.cli("doctor", "--json")
        self.assertEqual(code, 0)
        self.assertNotIn("hosts", json.loads(text))
