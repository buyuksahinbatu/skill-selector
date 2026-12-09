from __future__ import annotations

import json

from helpers import SelectorCase, write_skill


class GeminiSourceTests(SelectorCase):
    def setUp(self):
        super().setUp()
        self.config = self.home / ".gemini/config"
        self.plugins = self.config / "plugins"

    def entries(self):
        return {s["name"]: s["source"] for s in self.s.discover(self.env)[0]}

    def plugin(self, directory, manifest="plugin.json", data=None, text=None):
        root = self.plugins / directory
        write_skill(root / "skills", directory + "-skill", "plugin skill")
        if manifest is not None:
            path = root / manifest
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text if text is not None else json.dumps(data or {"name": directory}))
        return root

    def settings(self, plugins):
        self.config.mkdir(parents=True, exist_ok=True)
        (self.config / "config.json").write_text(json.dumps({"plugins": plugins}))

    def test_user_roots(self):
        write_skill(self.config / "skills", "agy-user", "x")
        write_skill(self.home / ".gemini/skills", "gem-user", "x")
        self.assertEqual(self.entries(), {"agy-user": "antigravity-user", "gem-user": "gemini-user"})

    def test_plugin_manifest_locations(self):
        self.plugin("rooted")
        self.plugin("native", ".antigravity-plugin/plugin.json")
        self.plugin("legacy", ".gemini-plugin/plugin.json")
        self.plugin("bare", manifest=None)
        self.assertEqual(self.entries(), {"rooted-skill": "antigravity-plugin:rooted",
                                          "native-skill": "antigravity-plugin:native",
                                          "legacy-skill": "antigravity-plugin:legacy"})

    def test_plugin_enablement(self):
        self.plugin("off-in-config")
        self.plugin("on-in-config", data={"disabled": True})
        self.plugin("installed-only")
        self.plugin("manifest-off", data={"disabled": True})
        self.plugin("jsonc", text='{\n  // comment\n  "disabled": true\n}')
        self.settings({"off-in-config": {"enabled": False}, "on-in-config": {"enabled": True},
                       "installed-only": {"installedFrom": {"path": "/x"}}})
        self.assertEqual(set(self.entries()), {"on-in-config-skill", "installed-only-skill", "jsonc-skill"})

    def test_malformed_config_keeps_plugins(self):
        self.plugin("kept")
        self.config.mkdir(parents=True, exist_ok=True)
        for text in ("{", '{"plugins": []}', '{"plugins": {"kept": 5}}'):
            with self.subTest(text=text):
                (self.config / "config.json").write_text(text)
                self.assertEqual(self.entries(), {"kept-skill": "antigravity-plugin:kept"})

    def test_only_skills_folder_is_indexed(self):
        root = self.plugin("kit")
        write_skill(root / "skills.all", "hidden-extra", "x")
        self.assertEqual(self.entries(), {"kit-skill": "antigravity-plugin:kit"})

    def test_symlinked_roots_are_indexed_once(self):
        write_skill(self.config / "skills", "shared", "x")
        (self.home / ".gemini/skills").symlink_to(self.config / "skills")
        self.assertEqual(self.entries(), {"shared": "antigravity-user"})
        claude = write_skill(self.root, "claude-only", "x").parent
        (self.config / "skills").rename(self.tmp / "moved")
        (self.config / "skills").symlink_to(claude)
        self.assertEqual(self.entries(), {"claude-only": "claude-user"})

    def test_existing_sources_keep_their_attribution(self):
        for root in (self.root, self.config / "skills", self.home / ".gemini/skills"):
            write_skill(root, "same", "identical")
        write_skill(self.env.codex_home / "plugins/cache/m/p/1/skills", "plug", "identical")
        write_skill(self.config / "skills", "plug", "identical")
        self.assertEqual(self.entries(), {"same": "claude-user", "plug": "codex-plugin:m/p"})

    def test_priority_and_exclusion(self):
        order = self.s.SOURCE_PRIORITY
        start = order.index("agents-user") + 1
        self.assertEqual(order[start:start + 3], ["antigravity-user", "antigravity-plugin", "gemini-user"])
        self.plugin("kit")
        write_skill(self.config / "skills", "agy-user", "x")
        self.state.mkdir()
        (self.state / "config.json").write_text('{"exclude_sources": ["antigravity-plugin"]}')
        self.assertEqual(self.entries(), {"agy-user": "antigravity-user"})

    def test_not_parkable_and_not_in_audit(self):
        write_skill(self.config / "skills", "agy-user", "x")
        actions, refusals = self.s.plan_park(self.env, ["agy-user"])
        self.assertEqual((actions, refusals), ([], [{"name": "agy-user", "reason": "not-parkable"}]))
        self.assertEqual([row["host"] for row in self.s.audit_report(self.env)["hosts"]], ["claude", "codex"])

    def test_old_index_version_is_rebuilt(self):
        write_skill(self.root, "one", "x")
        index = self.s.build_index(self.env)
        index["version"] = 5
        self.assertTrue(self.s.save_index(self.env, index))
        write_skill(self.config / "skills", "agy-user", "x")
        names = {s["name"] for s in self.s.load_index(self.env)["skills"]}
        self.assertEqual(names, {"one", "agy-user"})
        self.assertGreater(self.s.INDEX_VERSION, 5)
