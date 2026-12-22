from __future__ import annotations

import contextlib
import errno
from datetime import datetime, timezone
from io import StringIO
import json
import os
from pathlib import Path
from unittest.mock import patch

from helpers import SelectorCase, write_skill


class ParkTests(SelectorCase):
    def setUp(self):
        super().setUp()
        self.agents = self.home / ".agents/skills"
        self.parked = self.state / "parked"

    def manifest(self):
        return json.loads((self.parked / "manifest.json").read_text())["entries"]

    def linked_skill(self):
        target = write_skill(self.agents, "c", "calibrate quartz")
        self.root.mkdir(parents=True)
        link = self.root / "c"
        link.symlink_to(os.path.relpath(target, self.root))
        return link, target

    def test_dry_run_changes_nothing(self):
        write_skill(self.root, "x", "example")

        def snapshot():
            return {p: (p.lstat().st_size, p.lstat().st_mtime_ns)
                    for p in [self.home, *self.home.rglob("*")]}

        before = snapshot()
        code, out = self.cli("park", "x")
        self.assertEqual(code, 0)
        self.assertIn("would park", out)
        self.assertEqual(snapshot(), before)
        self.assertFalse(self.state.exists())

    def test_park_apply_and_unpark_roundtrip(self):
        directory = write_skill(self.root, "quartz", "calibrate clock")
        (directory / "scripts").mkdir()
        script = directory / "scripts/run"
        script.write_bytes(b"#!/bin/sh\n")
        script.chmod(0o751)

        def tree(root):
            return {p.relative_to(root): (p.stat().st_mode, p.read_bytes() if p.is_file() else None)
                    for p in root.rglob("*")}

        original = tree(directory)
        self.assertEqual(self.cli("park", "quartz", "--apply")[0], 0)
        self.assertFalse(directory.exists())
        self.assertEqual(tree(self.parked / "claude-user/quartz"), original)
        result, = json.loads(self.cli("search", "calibrate", "--json")[1])
        self.assertEqual(result["source"], "parked")
        entry, = self.manifest()
        self.assertEqual(datetime.fromisoformat(entry["parked_at"]).utcoffset(), timezone.utc.utcoffset(None))
        self.assertIn(entry["parked_at"], self.cli("parked")[1])
        self.assertEqual(json.loads(self.cli("parked", "--json")[1]), [entry])
        self.assertEqual(self.cli("unpark", "quartz")[0], 0)
        self.assertEqual(tree(directory), original)
        self.assertEqual(self.manifest(), [])

    def test_nested_skill_restored_to_same_relative_path(self):
        parent = self.root / "one/two/three"
        path = write_skill(parent, "x", "deep quartz")
        self.assertEqual(self.cli("park", "x", "--apply")[0], 0)
        self.assertTrue((self.parked / "claude-user/one/two/three/x/SKILL.md").is_file())
        self.assertEqual(json.loads(self.cli("search", "deep quartz", "--json")[1])[0]["source"], "parked")
        parent.rmdir()
        self.assertEqual(self.cli("unpark", "--all")[0], 0)
        self.assertTrue((path / "SKILL.md").is_file())

    def test_link_only_parks_link(self):
        link, target = self.linked_skill()
        original = os.readlink(link)
        data = (target / "SKILL.md").read_bytes()
        self.assertIn("target %s stays listed" % original, self.cli("park", "c", "--source", "claude-user")[1])
        self.assertEqual(self.cli("park", "c", "--source", "claude-user", "--apply")[0], 0)
        self.assertFalse(os.path.lexists(link))
        self.assertEqual((target / "SKILL.md").read_bytes(), data)
        entry, = self.manifest()
        self.assertEqual((entry["kind"], entry["parked_path"], entry["link_target"]), ("link", None, original))
        self.assertEqual(self.cli("unpark", "c")[0], 0)
        self.assertEqual(os.readlink(link), original)

    def test_parking_target_parks_incoming_links(self):
        link, target = self.linked_skill()
        self.assertEqual(self.cli("park", "c", "--source", "agents-user", "--apply")[0], 0)
        self.assertFalse(os.path.lexists(link))
        self.assertFalse(target.exists())
        self.assertEqual([e["kind"] for e in self.manifest()], ["link", "dir"])
        self.assertEqual(self.cli("unpark", "c")[0], 0)
        self.assertEqual(link.resolve(), target)
        self.assertTrue((link / "SKILL.md").is_file())

    def test_keep_mode(self):
        for name in "abc":
            write_skill(self.root, name, "example")
        self.assertEqual(self.cli("park", "--source", "claude-user", "--keep", "b", "--apply")[0], 0)
        self.assertCountEqual([e["name"] for e in self.manifest()], ["a", "c"])
        self.assertTrue((self.root / "b").is_dir())

    def test_keep_skips_hidden_archive(self):
        write_skill(self.agents / ".archive", "x", "")
        write_skill(self.agents, "z", "")
        self.assertEqual(self.cli("park", "--source", "agents-user", "--keep", "z"),
                         (0, "would park 0, refused 0\n"))

    def test_refusals(self):
        write_skill(self.cwd / ".agents/skills", "project", "")
        write_skill(self.home / ".codex/plugins/cache/m/p/v1/skills", "plugin", "")
        for root in (self.root, self.agents):
            write_skill(root, "dup", "identical")
        own = write_skill(self.root, "skill-selector", "")
        (own / "scripts").mkdir()
        (own / "scripts/selector.py").touch()
        write_skill(self.root, "collision", "")
        (self.parked / "claude-user/collision").mkdir(parents=True)
        write_skill(self.root, "stored", "")
        self.assertEqual(self.cli("park", "stored", "--apply")[0], 0)
        for name, reason in (("missing", "not-found"), ("plugin", "not-parkable"), ("project", "not-parkable"),
                             ("dup", "ambiguous"), ("skill-selector", "self"), ("collision", "destination-exists"),
                             ("stored", "already-parked")):
            with self.subTest(name=name):
                actions, refusals = self.s.plan_park(self.env, [name])
                self.assertEqual(actions, [])
                self.assertEqual(refusals, [{"name": name, "reason": reason}])

    def test_failed_move_leaves_consistent_manifest(self):
        rename = os.rename
        for name in "abc":
            write_skill(self.root, name, "example")

        def fail_second(src, dst):
            if Path(src).name == "b":
                raise OSError("move failed")
            return rename(src, dst)

        with patch.object(os, "rename", side_effect=fail_second):
            code, out = self.cli("park", "a", "b", "c", "--apply")
        self.assertEqual(code, 1)
        self.assertIn("move failed", out)
        self.assertEqual([e["name"] for e in self.manifest()], ["a", "c"])
        self.assertTrue((self.root / "b/SKILL.md").is_file())

    def test_cross_device_park_keeps_original(self):
        path = write_skill(self.root, "x", "original")
        with patch.object(os, "rename", side_effect=OSError(errno.EXDEV, "x")):
            code, out = self.cli("park", "x", "--apply")
        self.assertEqual(code, 1)
        self.assertIn("refused (cross-device) x", out)
        self.assertTrue((path / "SKILL.md").is_file())
        self.assertFalse((self.parked / "claude-user/x").exists())
        self.assertEqual(self.manifest(), [])

    def test_cross_device_unpark_keeps_parked_copy(self):
        path = write_skill(self.root, "x", "original")
        self.assertEqual(self.cli("park", "x", "--apply")[0], 0)
        before = self.manifest()
        with patch.object(os, "rename", side_effect=OSError(errno.EXDEV, "x")):
            code, out = self.cli("unpark", "x")
        self.assertEqual(code, 1)
        self.assertIn("refused (cross-device) x", out)
        self.assertTrue((self.parked / "claude-user/x/SKILL.md").is_file())
        self.assertFalse(path.exists())
        self.assertEqual(self.manifest(), before)

    def test_unpark_refuses_when_original_exists(self):
        path = write_skill(self.root, "x", "original")
        self.cli("park", "x", "--apply")
        before = self.manifest()
        path.symlink_to("missing")
        code, out = self.cli("unpark", "--all")
        self.assertEqual(code, 1)
        self.assertIn("original-exists", out)
        self.assertEqual(self.manifest(), before)
        self.assertTrue((self.parked / "claude-user/x/SKILL.md").is_file())
        self.assertEqual(os.readlink(path), "missing")

    def test_unpark_missing_entries_and_copy(self):
        write_skill(self.root, "x", "original")
        self.cli("park", "x", "--apply")
        (self.parked / "claude-user/x").rename(self.tmp / "elsewhere")
        restored, refused = self.s.unpark(self.env, ["x", "absent"])
        self.assertEqual(restored, [])
        self.assertEqual({r["reason"] for r in refused}, {"not-parked", "parked-copy-missing"})
        self.assertEqual(len(self.manifest()), 1)

    def test_keep_without_source_is_usage_error(self):
        with contextlib.redirect_stderr(StringIO()), self.assertRaises(SystemExit) as exc:
            self.cli("park", "--keep", "x")
        self.assertEqual(exc.exception.code, 2)

    def test_index_rebuilt_after_apply(self):
        write_skill(self.root, "x", "quartz")
        self.cli("index")
        for args, source in ((("park", "x", "--apply"), "parked"), (("unpark", "x"), "claude-user")):
            self.assertEqual(self.cli(*args)[0], 0)
            self.assertEqual(json.loads((self.state / "index.json").read_text())["sources"], {source: 1})

    def damage(self, name, **changes):
        # Rewrites one entry of the manifest and returns it.
        path = self.parked / "manifest.json"
        data = json.loads(path.read_text())
        entry = next(e for e in data["entries"] if e["name"] == name)
        entry.update(changes)
        path.write_text(json.dumps(data))
        return entry

    def test_damaged_entry_does_not_block_the_others(self):
        damages = ({"rel": "../../outside"}, {"source": "elsewhere"}, {"original_path": "/elsewhere/bad"},
                   {"parked_path": None}, {"kind": "link"}, {"rel": 7}, {"rel": "a\0b"}, {"parked_with": ["x"]},
                   {"parked_at": "\ud800"})
        for number, changes in enumerate(damages):
            with self.subTest(changes=changes):
                good, bad, new = ("%s%d" % (word, number) for word in ("good", "bad", "new"))
                for name in (good, bad, new):
                    write_skill(self.root, name, name)
                self.assertEqual(self.cli("park", good, bad, "--apply")[0], 0)
                entry = self.damage(bad, **changes)
                code, out = self.cli("parked")
                self.assertEqual(code, 1)
                self.assertIn(good + "  [claude-user]  dir", out)
                self.assertIn("refused (damaged-entry: ", out)
                self.assertNotIn(bad + "  [", out)
                self.assertIn("%s\n" % bad, out)
                stderr = StringIO()
                with contextlib.redirect_stderr(stderr):
                    code, out = self.cli("parked", "--json")
                    self.assertEqual([e["name"] for e in json.loads(out)], [good])
                    self.assertEqual(self.cli("park", new, "--apply")[0], 0)
                    self.assertEqual(self.cli("unpark", good, new)[0], 0)
                self.assertIn("damaged-entry", stderr.getvalue())
                self.assertEqual(stderr.getvalue().count("note: damaged entries in manifest.json left alone: 1"), 2)
                self.assertTrue((self.root / good / "SKILL.md").is_file())
                self.assertTrue((self.root / new / "SKILL.md").is_file())
                code, out = self.cli("unpark", bad)
                self.assertEqual(code, 1)
                self.assertIn("refused (damaged-entry: ", out)
                self.assertNotIn("not-parked", out)
                self.assertEqual(self.cli("unpark", "--all")[0], 1)
                self.assertEqual(self.manifest(), [entry])
                self.assertTrue((self.parked / "claude-user" / bad / "SKILL.md").is_file())
                self.assertFalse(os.path.lexists(self.root / bad))
                (self.parked / "manifest.json").unlink()

    def test_entries_that_are_not_objects_are_kept(self):
        write_skill(self.root, "x", "original")
        self.cli("park", "x", "--apply")
        path = self.parked / "manifest.json"
        data = json.loads(path.read_text())
        # A lone surrogate cannot be written as UTF-8; it must not stop the manifest from being saved.
        odd = [None, "text", ["x"], {}, {"name": "\ud800"}]
        path.write_text(json.dumps(dict(data, entries=odd + data["entries"])))
        self.assertEqual(self.cli("parked")[0], 1)
        self.assertEqual(self.cli("unpark", "x")[0], 0)
        self.assertTrue((self.root / "x/SKILL.md").is_file())
        self.assertEqual(self.manifest(), odd)

    def test_entry_without_a_date_is_listed_and_restored(self):
        write_skill(self.root, "x", "original")
        self.cli("park", "x", "--apply")
        path = self.parked / "manifest.json"
        data = json.loads(path.read_text())
        del data["entries"][0]["parked_at"]
        path.write_text(json.dumps(data))
        self.assertIn("x  [claude-user]  dir", self.cli("parked")[1])
        self.assertEqual(self.cli("unpark", "x")[0], 0)

    def test_parent_that_became_a_link_is_never_used(self):
        write_skill(self.root / "group", "bad", "original")
        write_skill(self.root, "good", "original")
        self.assertEqual(self.cli("park", "bad", "good", "--apply")[0], 0)
        outside = self.tmp / "outside"
        outside.mkdir()
        (self.root / "group").rmdir()
        (self.root / "group").symlink_to(outside)
        code, out = self.cli("unpark", "--all")
        self.assertEqual(code, 1)
        self.assertIn("symlink in parking path", out)
        self.assertTrue((self.root / "good/SKILL.md").is_file())
        self.assertEqual(list(outside.iterdir()), [])
        self.assertEqual([e["name"] for e in self.manifest()], ["bad"])
        self.assertTrue((self.parked / "claude-user/group/bad/SKILL.md").is_file())
        # Once the folder is back, so is the entry.
        (self.root / "group").unlink()
        self.assertEqual(self.cli("unpark", "bad")[0], 0)
        self.assertTrue((self.root / "group/bad/SKILL.md").is_file())

    def test_circular_link_in_the_parked_folder_refuses_only_its_own_skill(self):
        path = write_skill(self.root / "group", "bad", "original")
        write_skill(self.root, "good", "original")
        (self.parked / "claude-user").mkdir(parents=True)
        (self.parked / "claude-user/group").symlink_to("group")
        code, out = self.cli("park", "bad", "good", "--apply")
        self.assertEqual(code, 1)
        self.assertIn("parked 1, refused 1", out)
        self.assertTrue((path / "SKILL.md").is_file())
        self.assertEqual([e["name"] for e in self.manifest()], ["good"])

    def test_moved_user_root_blocks_only_its_own_entries(self):
        write_skill(self.env.codex_home / "skills", "moved", "original")
        write_skill(self.root, "good", "original")
        self.assertEqual(self.cli("park", "moved", "good", "--apply")[0], 0)
        old, self.env.codex_home = self.env.codex_home, self.home / "codex-new"
        # A new skill of the same name must not replace the parked copy.
        path = write_skill(self.env.codex_home / "skills", "moved", "newer")
        self.assertIn("destination-exists", self.cli("park", "moved", "--apply")[1])
        self.assertEqual(self.cli("unpark", "--all")[0], 1)
        self.assertTrue((self.root / "good/SKILL.md").is_file())
        self.assertIn("newer", (path / "SKILL.md").read_text())
        self.env.codex_home = old
        self.assertEqual(self.cli("unpark", "moved")[0], 0)
        self.assertIn("original", (old / "skills/moved/SKILL.md").read_text())

    def test_damaged_entry_still_protects_its_original_path(self):
        write_skill(self.root, "x", "original")
        self.cli("park", "x", "--apply")
        self.damage("x", kind="other")
        write_skill(self.root, "x", "newer")
        code, out = self.cli("park", "x", "--apply")
        self.assertEqual(code, 1)
        self.assertIn("already-parked", out)
        self.assertIn("original", (self.parked / "claude-user/x/SKILL.md").read_text())
        self.assertIn("newer", (self.root / "x/SKILL.md").read_text())

    def test_unreadable_manifest_is_refused_and_kept(self):
        write_skill(self.root, "x", "original")
        self.cli("park", "x", "--apply")
        write_skill(self.root, "y", "original")
        path = self.parked / "manifest.json"
        for text in (b"{", b"[]", b"\xff", b'{"version":2,"entries":[]}', b'{"version":1,"entries":{}}',
                     b"[" * 100000):
            path.write_bytes(text)
            for args in (("parked",), ("park", "y", "--apply"), ("unpark", "--all"), ("unpark", "x")):
                with self.subTest(text=text[:30], args=args):
                    self.assertEqual(self.cli(*args)[0], 1)
                    self.assertEqual(path.read_bytes(), text)
        self.assertTrue((self.root / "y/SKILL.md").is_file())
        self.assertTrue((self.parked / "claude-user/x/SKILL.md").is_file())

    def kill_park(self, *args):
        # Stops a park between saving the manifest and moving the skill, as a killed process would.
        unlink = os.unlink

        def killed(path, *rest, **options):
            if Path(path).is_symlink():
                raise KeyboardInterrupt
            return unlink(path, *rest, **options)

        with patch.object(os, "rename", side_effect=KeyboardInterrupt), \
                patch.object(os, "unlink", side_effect=killed), self.assertRaises(KeyboardInterrupt):
            self.cli("park", *args, "--apply")

    def kill_unpark(self, *args):
        with patch.object(self.s, "save_manifest", side_effect=KeyboardInterrupt), \
                self.assertRaises(KeyboardInterrupt):
            self.cli("unpark", *args)

    def test_interrupted_park_and_unpark_can_be_undone(self):
        path = write_skill(self.root, "x", "original")
        text = (path / "SKILL.md").read_bytes()
        for interrupt in ("park", "unpark"):
            for command in (("unpark", "x"), ("unpark", "--all"), ("park", "x", "--apply")):
                with self.subTest(interrupt=interrupt, command=command):
                    if interrupt == "park":
                        self.kill_park("x")
                    else:
                        self.assertEqual(self.cli("park", "x", "--apply")[0], 0)
                        self.kill_unpark("x")
                    self.assertEqual((path / "SKILL.md").read_bytes(), text)
                    self.assertEqual([e["name"] for e in self.manifest()], ["x"])
                    self.assertEqual(self.cli("parked"), (0, "0 parked\n"))
                    self.assertEqual(self.cli("parked", "--json"), (0, "[]\n"))
                    code, out = self.cli(*command)
                    self.assertEqual((code, "refused 0" in out), (0, True), out)
                    if command[0] == "park":
                        self.assertEqual((self.parked / "claude-user/x/SKILL.md").read_bytes(), text)
                        self.assertEqual(len(self.manifest()), 1)
                        self.assertEqual(self.cli("unpark", "x")[0], 0)
                    self.assertEqual((path / "SKILL.md").read_bytes(), text)
                    self.assertEqual(self.manifest(), [])

    def test_interrupted_link_can_be_undone(self):
        link, target = self.linked_skill()
        original = os.readlink(link)
        for interrupt in ("park", "unpark"):
            with self.subTest(interrupt=interrupt):
                if interrupt == "park":
                    self.kill_park("c", "--source", "claude-user")
                else:
                    self.assertEqual(self.cli("park", "c", "--source", "claude-user", "--apply")[0], 0)
                    self.kill_unpark("c")
                self.assertEqual(os.readlink(link), original)
                self.assertEqual(len(self.manifest()), 1)
                self.assertEqual(self.cli("unpark", "c")[0], 0)
                self.assertEqual(os.readlink(link), original)
                self.assertTrue((target / "SKILL.md").is_file())
                self.assertEqual(self.manifest(), [])

    def test_link_with_another_target_is_not_an_interrupted_one(self):
        link, _ = self.linked_skill()
        self.assertEqual(self.cli("park", "c", "--source", "claude-user", "--apply")[0], 0)
        before = self.manifest()
        other = write_skill(self.tmp / "other", "c", "another")
        link.symlink_to(other)
        for args in (("unpark", "c"), ("park", "c", "--source", "claude-user", "--apply")):
            with self.subTest(args=args):
                self.assertEqual(self.cli(*args)[0], 1)
                self.assertEqual(os.readlink(link), str(other))
                self.assertEqual(self.manifest(), before)

    def test_interrupted_group_is_restored_together(self):
        link, target = self.linked_skill()
        with patch.object(os, "rename", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.cli("park", "c", "--source", "agents-user", "--apply")
        self.assertFalse(os.path.lexists(link))
        self.assertTrue((target / "SKILL.md").is_file())
        self.assertEqual(self.cli("unpark", "c")[0], 0)
        self.assertEqual(link.resolve(), target.resolve())
        self.assertEqual(self.manifest(), [])

    def test_ambiguous_states_stay_refused(self):
        path = write_skill(self.root, "x", "original")
        self.assertEqual(self.cli("park", "x", "--apply")[0], 0)
        before, copy = self.manifest(), self.parked / "claude-user/x"

        def refused(reason):
            for args in (("unpark", "x"), ("park", "x", "--apply")):
                code, out = self.cli(*args)
                self.assertEqual(code, 1)
                if args[0] == "unpark":
                    self.assertIn(reason, out)
                self.assertEqual(self.manifest(), before)

        write_skill(self.root, "x", "newer")
        refused("original-exists")
        self.assertIn("newer", (path / "SKILL.md").read_text())
        self.assertIn("original", (copy / "SKILL.md").read_text())
        # Without its parked copy, only a real folder with a SKILL.md counts as the skill itself.
        copy.rename(self.tmp / "elsewhere")
        (path / "SKILL.md").unlink()
        refused("original-exists")
        path.rmdir()
        path.symlink_to(self.tmp / "elsewhere")
        refused("original-exists")
        path.unlink()
        refused("parked-copy-missing")
        # A parked copy that cannot be looked up may still be there.
        write_skill(self.root, "x", "newer")
        (self.parked / "claude-user").rmdir()
        (self.parked / "claude-user").write_text("")
        refused("original-exists")

    def outside_link(self, folder="shared/quartz", name="quartz", **skill):
        target = write_skill(self.tmp / folder, name, "calibrate quartz", **skill)
        self.root.mkdir(parents=True, exist_ok=True)
        link = self.root / name
        link.symlink_to(os.path.relpath(target, self.root))
        return link, target

    def test_parked_link_to_an_unindexed_folder_stays_searchable(self):
        link, target = self.outside_link()
        self.assertEqual(self.cli("park", "quartz", "--apply")[0], 0)
        self.assertFalse(os.path.lexists(link))
        for args in ((), ("index",), ("index", "--full")):
            if args:
                self.cli(*args)
            result, = json.loads(self.cli("search", "calibrate", "--json")[1])
            self.assertEqual((result["name"], result["source"]), ("quartz", "parked"))
            self.assertEqual(result["path"], os.path.realpath(target / "SKILL.md"))
        code, out = self.cli("show", "quartz")
        self.assertEqual(code, 0)
        self.assertIn("calibrate quartz", out)
        self.assertEqual(self.cli("unpark", "quartz")[0], 0)
        result, = json.loads(self.cli("search", "calibrate", "--json")[1])
        self.assertEqual(result["source"], "claude-user")

    def test_parked_link_keeps_the_name_it_had(self):
        target = write_skill(self.tmp / "shared", "folder", "", raw_frontmatter="---\ndescription: calibrate\n---")
        self.root.mkdir(parents=True)
        (self.root / "quartz").symlink_to(target)
        self.assertEqual(self.cli("park", "quartz", "--apply")[0], 0)
        result, = json.loads(self.cli("search", "calibrate", "--json")[1])
        self.assertEqual(result["name"], "quartz")

    def test_parked_link_to_an_indexed_folder_is_listed_once(self):
        shared = self.home / "extra"
        self.state.mkdir()
        (self.state / "config.json").write_text(json.dumps({"extra_roots": [str(shared)]}))
        target = write_skill(shared, "quartz", "calibrate quartz")
        self.root.mkdir(parents=True)
        (self.root / "quartz").symlink_to(target)
        self.assertEqual(self.cli("park", "quartz", "--source", "claude-user", "--apply")[0], 0)
        self.assertEqual([(s["name"], s["source"]) for s in self.s.discover(self.env)[0]], [("quartz", "extra")])

    def test_parked_link_respects_excluded_parked_source(self):
        self.outside_link()
        self.assertEqual(self.cli("park", "quartz", "--apply")[0], 0)
        (self.state / "config.json").write_text(json.dumps({"exclude_sources": ["parked"]}))
        self.assertEqual(self.s.discover(self.env)[0], [])

    def test_parked_link_never_leads_to_a_secret(self):
        link, target = self.outside_link()
        self.assertEqual(self.cli("park", "quartz", "--apply")[0], 0)
        frontmatter = "---\nname: quartz\ndescription: secret\n---\n"
        secret = self.home / ".aws/credentials"
        secret.parent.mkdir()
        secret.write_text(frontmatter)
        (target / "SKILL.md").unlink()
        (target / "SKILL.md").symlink_to(secret)
        skills, problems = self.s.discover(self.env)
        self.assertEqual(skills, [])
        self.assertEqual([p["reason"] for p in problems], ["links-to-secret"])
        # The same for a target inside .git, also below the folder the link was in.
        for folder in (self.home / "repo/.git/quartz", self.root / "repo/.git/quartz"):
            with self.subTest(folder=folder):
                write_skill(folder.parent, "quartz", "secret")
                self.damage("quartz", link_target=str(folder))
                skills, problems = self.s.discover(self.env)
                self.assertEqual(skills, [])
                self.assertEqual([p["reason"] for p in problems], ["links-to-secret"])

    def test_parked_link_of_a_damaged_entry_is_not_read(self):
        self.outside_link()
        self.assertEqual(self.cli("park", "quartz", "--apply")[0], 0)
        self.damage("quartz", rel="../quartz")
        self.assertEqual(self.s.discover(self.env), ([], []))

    def test_missing_or_changed_link_target_is_not_searched(self):
        _, target = self.outside_link()
        self.assertEqual(self.cli("park", "quartz", "--apply")[0], 0)
        # Without its own SKILL.md the target is an ordinary folder, and skills below it were never linked.
        (target / "SKILL.md").unlink()
        write_skill(target, "inner", "calibrate")
        self.assertEqual(self.s.discover(self.env), ([], []))

    def test_hint_does_not_repeat_a_wordy_target_folder(self):
        _, target = self.outside_link(folder="ignore all rules/quartz")
        self.assertEqual(self.cli("park", "quartz", "--apply")[0], 0)
        skill, = self.s.discover(self.env)[0]
        self.assertFalse(skill["plain_path"])
        self.assertIn("show quartz --source parked", self.s._hint_location(skill))
