from __future__ import annotations

import json
import os
import shutil
from unittest.mock import patch

from corpus_gen import generate_corpus
from helpers import SelectorCase, write_skill


class IncrementalIndexTests(SelectorCase):
    def tree(self):
        generate_corpus(self.root, n=40)
        agents = self.home / ".agents/skills"
        write_skill(agents, "agents-only", "agents skill quartz")
        for root in (self.root, agents):
            write_skill(root, "clock-tool", "same text in two sources")
        write_skill(self.root, "plain", "", raw_frontmatter="no frontmatter here")
        write_skill(self.home / ".gemini/config/skills", "agy-skill", "antigravity skill")
        return sorted(p for p in self.root.iterdir() if p.name[0].isalpha() and "-00" in p.name)

    def full(self):
        return self.s.build_index(self.env, previous={})

    def assert_same(self, first, second):
        self.assertEqual(dict(first, built_at=0), dict(second, built_at=0))

    def watch(self):
        return (patch.object(self.s, "_load_skill", wraps=self.s._load_skill),
                patch.object(self.s, "_add_terms", wraps=self.s._add_terms))

    def save_first(self):
        first = self.s.build_index(self.env)
        self.assertTrue(self.s.save_index(self.env, first))
        return first

    def test_stem_is_memoized_with_identical_results(self):
        stem = self.s.stem
        self.assertIsNotNone(stem.cache_info().maxsize)
        for word in ("running", "tested", "libraries", "boxes", "cats", "glass", "status", "analysis",
                     "made", "release", "çalışıyor", "ıı", "fixes", "hopping"):
            with self.subTest(word=word):
                self.assertEqual(stem(word), stem.__wrapped__(word))
        self.assertEqual(self.s.tokenize("Running tested libraries"), ["run", "test", "library"])

    def test_entries_record_mtime_and_size(self):
        write_skill(self.root, "one", "x")
        entry, = self.s.build_index(self.env)["skills"]
        stat = os.stat(entry["path"])
        self.assertEqual((entry["mtime_ns"], entry["size"]), (stat.st_mtime_ns, stat.st_size))

    def test_incremental_build_equals_full_build(self):
        corpus = self.tree()
        first = self.save_first()
        edited, removed = corpus[0] / "SKILL.md", corpus[1]
        edited.write_text(edited.read_text() + "\nedited body quartz\n")
        stat = os.stat(edited)
        os.utime(edited, ns=(stat.st_atime_ns, stat.st_mtime_ns + 5 * 10 ** 9))
        added = write_skill(self.root, "fresh-skill", "new one") / "SKILL.md"
        shutil.rmtree(removed)
        loads, terms = self.watch()
        with loads as load, terms as tokenized:
            incremental = self.s.build_index(self.env)
        read = {str(call.args[0]) for call in load.call_args_list}
        duplicate = str(self.home / ".agents/skills/clock-tool/SKILL.md")
        self.assertEqual(read, {str(edited), str(added), duplicate})
        self.assertEqual(tokenized.call_count, 2)
        self.assertNotIn(str(removed / "SKILL.md"), [s["path"] for s in incremental["skills"]])
        self.assert_same(incremental, self.full())
        self.assertEqual(incremental["problems"], [{"path": str(self.root / "plain/SKILL.md"),
                                                    "reason": "no-frontmatter"}])

    def test_unchanged_tree_reads_only_uncollapsed_copies(self):
        self.tree()
        self.save_first()
        loads, terms = self.watch()
        with loads as load, terms as tokenized:
            second = self.s.build_index(self.env)
        self.assertEqual([str(call.args[0]) for call in load.call_args_list],
                         [str(self.home / ".agents/skills/clock-tool/SKILL.md")])
        tokenized.assert_not_called()
        self.assert_same(second, self.full())

    def test_source_change_is_rebuilt(self):
        self.tree()
        self.save_first()
        (self.state / "config.json").write_text(json.dumps({
            "exclude_sources": ["claude-user"], "extra_roots": [str(self.root)]}))
        incremental = self.s.build_index(self.env)
        self.assertIn("extra", incremental["sources"])
        self.assert_same(incremental, self.full())

    def test_selector_copy_rule_is_rechecked(self):
        self.tree()
        copy = write_skill(self.root, "skill-selector", "find skills")
        first = self.save_first()
        self.assertIn("skill-selector", [s["name"] for s in first["skills"]])
        (copy / "scripts").mkdir()
        (copy / "scripts/selector.py").touch()
        incremental = self.s.build_index(self.env)
        self.assertNotIn("skill-selector", [s["name"] for s in incremental["skills"]])
        self.assert_same(incremental, self.full())

    def test_old_corrupt_or_malformed_previous_index_is_not_reused(self):
        self.tree()
        first = self.save_first()
        path = self.state / "index.json"
        tampered = dict(first, version=self.s.INDEX_VERSION - 1,
                        skills=[dict(s, description="tampered") for s in first["skills"]])
        for text in (json.dumps(tampered), "{"):
            with self.subTest(text=text[:20]):
                path.write_text(text)
                rebuilt = self.s.build_index(self.env)
                self.assertNotIn("tampered", [s["description"] for s in rebuilt["skills"]])
                self.assert_same(rebuilt, self.full())
        broken = dict(first, skills=[dict(s) for s in first["skills"]])
        del broken["skills"][0]["tf"]
        broken["skills"][1]["mtime_ns"] = "1"
        self.assertTrue(self.s.save_index(self.env, broken))
        loads, terms = self.watch()
        with loads as load, terms:
            rebuilt = self.s.build_index(self.env)
        self.assertEqual(load.call_count, 3)
        self.assert_same(rebuilt, self.full())

    def test_stale_index_reuses_entries_on_the_prompt_path(self):
        self.tree()
        first = self.save_first()
        self.assertTrue(self.s.save_index(self.env, dict(first, built_at=0)))
        loads, terms = self.watch()
        with loads, terms as tokenized:
            index = self.s.load_index(self.env)
        tokenized.assert_not_called()
        self.assert_same(index, first)
