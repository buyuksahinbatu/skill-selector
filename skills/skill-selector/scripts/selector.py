from __future__ import annotations

import argparse
from collections import Counter, deque
from contextlib import contextmanager
from datetime import datetime, timezone
import errno
from functools import lru_cache
import hashlib
from itertools import islice
import json
import math
import os
from pathlib import Path
import re
import shlex
import sys
import tempfile
import time
from types import SimpleNamespace
import unicodedata
from zipfile import ZIP_DEFLATED, ZipFile


STOPWORDS = frozenset("""the a an and or of to in on for with use when this that is are be
it you your my me we can please ve bir bu için ile
de da ki mi mı mu mü ne var yok et bak hangi gibi ama çok daha en her şu o bi ya olarak olan kadar
sonra şimdi nasıl neden niye evet hayır tamam ben sen biz siz onu bunu şunu bana sana artık hep hiç
sadece yine zaten şey bunlar onlar burada orada""".split())


def parse_frontmatter(text):
    lines = text.lstrip("\ufeff").splitlines(keepends=True)
    if not lines or lines[0].rstrip() != "---":
        return {}, text
    end = next((i for i in range(1, len(lines)) if lines[i].rstrip() == "---"), None)
    if end is None:
        return {}, text
    meta = {}
    i = 1
    while i < end:
        match = re.fullmatch(r"([\w-]+):\s*(.*)", lines[i].rstrip())
        i += 1
        if not match:
            continue
        key, first = match.groups()
        rest = []
        while i < end and (lines[i][:1].isspace() or not lines[i].strip()):
            rest.append(lines[i].rstrip("\r\n"))
            i += 1
        if first in ("|", "|-"):
            indent = min((len(v) - len(v.lstrip()) for v in rest if v.strip()), default=0)
            value = "\n".join(v[indent:] for v in rest).rstrip()
        else:
            parts = [] if first in (">", ">-") else [first]
            value = " ".join(v.strip() for v in parts + rest if v.strip())
            if len(value) >= 2 and value[0] == value[-1] == "'":
                value = value[1:-1].replace("''", "'")
            elif len(value) >= 2 and value[0] == value[-1] == '"':
                try:
                    value = json.loads(value)
                except ValueError:
                    value = value[1:-1]
        meta[key.lower()] = value
    return meta, "".join(lines[end + 1:])


def _undouble(t):
    return t[:-1] if len(t) > 2 and t[-1] == t[-2] and t[-1] not in "lsz" else t


# A build stems close to a million words but only a few tens of thousands of distinct ones.
@lru_cache(maxsize=65536)
def stem(t):
    if len(t) > 5 and t.endswith("ing"):
        t = _undouble(t[:-3])
    elif len(t) > 4 and t.endswith("ed") and not t.endswith("eed"):
        t = _undouble(t[:-2])
    elif len(t) > 4 and t.endswith("ies"):
        t = t[:-3] + "y"
    elif len(t) > 4 and t.endswith("es") and t[:-2].endswith(("s", "x", "z", "ch", "sh")):
        t = t[:-2]
    elif len(t) > 3 and t.endswith("s") and not t.endswith(("ss", "us", "is")):
        t = t[:-1]
    if len(t) > 4 and t.endswith("e"):
        t = t[:-1]
    return t


def tokenize(text):
    text = text.replace("İ", "i").lower()
    return [stem(t) for t in re.findall(r"[^\W_]+", text) if len(t) >= 2 and t not in STOPWORDS]


INDEX_VERSION = 9
INDEX_MAX_AGE_S = 86400
SKILL_MAX_BYTES = 1024 * 1024
# Project skills are read again on every call, so less of each file is read.
PROJECT_SKILL_MAX_BYTES = 64 * 1024
NAME_DISPLAY_CHARS = 64
UNSAFE_CATEGORIES = frozenset({"Cc", "Cf", "Zl", "Zp", "Cs"})
# Lone surrogates come from JSON escapes in frontmatter or undecodable file names; UTF-8 cannot store them.
SURROGATES = re.compile("[\ud800-\udfff]")
# Characters that show nothing but are not in a removed category; variation selectors can encode hidden text.
INVISIBLE = re.compile("[\u034f\u115f\u1160\u17b4\u17b5\u180b-\u180f\u2065\u2800\u3164\ufe00-\ufe0f\uffa0"
                       "\ufff0-\ufff8\U000e0000-\U000e0fff]")
# The ones no file name needs: not assigned yet, but reserved to show nothing.
UNSAFE_IN_PATH = re.compile("[\u2065\ufff0-\ufff8\U000e0000-\U000e00ff\U000e01f0-\U000e0fff]")
SAFE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,63}\Z")
SAFE_SOURCE = re.compile(r"[a-z-]+(?::[A-Za-z0-9._:@/+-]{1,128})?\Z")
PLAIN_FOLDER = re.compile(r"[A-Za-z0-9._:@+-]{1,64}\Z")
# Hosts cut descriptions at about this length, so words after it do not count for matching either.
DESCRIPTION_TERM_CHARS = 1536
BODY_CHARS = 2000
YAML_TRUE = re.compile(r"""\s*["']?true["']?\s*(?:\s#.*)?\Z""", re.IGNORECASE)
MAX_DEPTH = 4
WEIGHTS = {"name": 3, "description": 2, "body": 1}
DEFAULT_CONFIG = {"extra_roots": [], "exclude_sources": [], "hook_suggestions": True,
                  "hook_reminders": True, "hook_candidates": False, "reminder_limit": 1, "top": 3,
                  "listing_budget_chars": {}}
SOURCE_PRIORITY = ["claude-user", "claude-plugin", "codex-user", "agents-user",
                   "antigravity-user", "antigravity-plugin", "gemini-user",
                   "codex-plugin", "sandbox", "library", "parked", "extra", "project"]


def _clean(text: str, limit: int | None = None) -> str:
    text = INVISIBLE.sub("", text)
    text = "".join(" " if unicodedata.category(c) in UNSAFE_CATEGORIES else c for c in text)
    text = re.sub(r"\[skill-selector\]", " ", " ".join(text.split()), flags=re.IGNORECASE)
    return " ".join(text.split())[:limit]


def _unsafe(path: str) -> bool:
    return bool(UNSAFE_IN_PATH.search(path)) or any(unicodedata.category(c) in UNSAFE_CATEGORIES for c in path)


def _display_path(path: str) -> str:
    # Discovery rejects unsafe paths, so a normal path is printed verbatim and stays loadable;
    # only a tampered or stale index entry, or a file inside a skill, needs cleaning.
    return _clean(path) if _unsafe(path) or "[skill-selector]" in path.lower() else path


class Env(SimpleNamespace):
    @classmethod
    def from_os(cls, environ=None, cwd=None):
        environ = dict(os.environ if environ is None else environ)
        home = Path(environ["HOME"]) if environ.get("HOME") else Path.home()
        return cls(home=home, cwd=Path(cwd or Path.cwd()),
                   state_dir=Path(environ.get("SKILL_SELECTOR_HOME") or home / ".skill-selector"),
                   codex_home=Path(environ.get("CODEX_HOME") or home / ".codex"),
                   sandbox_root=Path(environ.get("SKILL_SELECTOR_SANDBOX_ROOT") or "/mnt/skills"),
                   skill_dir=Path(__file__).resolve().parents[1], environ=environ)


def _read_object(path):
    try:
        obj = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, RecursionError):
        return {}
    return obj if isinstance(obj, dict) else {}


def load_config(env):
    config = DEFAULT_CONFIG.copy()
    saved = _read_object(env.state_dir / "config.json")
    for key, default in config.items():
        value = saved.get(key)
        if type(value) is not type(default):
            continue
        if isinstance(value, list) and not all(isinstance(v, str) for v in value):
            continue
        if (key == "top" and value < 1) or (key == "reminder_limit" and value < 0):
            continue
        config[key] = value
    return config


HOSTS = ("claude", "codex", "antigravity")
# Source families each host loads itself, in the order a host-aware search prefers them.
HOST_SOURCES = {"claude": ("claude-user", "claude-plugin"),
                "codex": ("codex-user", "codex-plugin", "agents-user"),
                "antigravity": ("antigravity-user", "antigravity-plugin", "gemini-user")}
PARKABLE_SOURCES = ("claude-user", "codex-user", "agents-user")
# The reference Claude Code listing matches its user and plugin sources.
HOST_LISTING_SOURCES = {"claude": {"claude-user", "claude-plugin"},
                        "codex": {"codex-user", "codex-plugin", "agents-user"}}


def _user_roots(env):
    return list(zip(PARKABLE_SOURCES, (env.home / ".claude/skills", env.codex_home / "skills",
                                       env.home / ".agents/skills")))


def _kept(source, path, excluded):
    return source not in excluded and source.split(":")[0] not in excluded and path.is_dir()


def _folder_id(path):
    # Paths to one folder can differ in letter case, which realpath keeps on macOS.
    try:
        return _inode(Path(path))
    except OSError:
        return os.path.realpath(path)


def _below_home(env, cwd):
    # The working directory and its parents, up to the home folder or a parent of it: those hold files
    # that belong to no project.
    home = Path(os.path.realpath(env.home))
    beyond = {_folder_id(folder) for folder in (home, *home.parents)}
    folders = []
    for folder in (cwd, *cwd.parents):
        if _folder_id(folder) in beyond:
            break
        folders.append(folder)
    return folders


def _repo_root(env):
    # The nearest folder with .git, else the working directory. None in the home folder and its parents.
    folders = _below_home(env, Path(os.path.realpath(env.cwd)))
    return next((f for f in folders if os.path.lexists(f / ".git")), folders[0] if folders else None)


def _project_roots(env):
    # (source, path, boundary) of every root that depends on the working directory. The repository's author
    # controls what is in them, so links may not leave the boundary.
    config, repo, cwd = load_config(env), _repo_root(env), env.cwd.absolute()
    user_paths = {_folder_id(path) for _, path in _user_roots(env)}
    roots = []
    for host in (".claude", ".agents", ".codex"):
        path = cwd / host / "skills"
        if _folder_id(path) not in user_paths:
            roots.append(("project", path, repo or Path(os.path.realpath(path))))
    for extra in config["extra_roots"]:
        if not os.path.isabs(extra):
            # The user may point a relative root outside the repository on purpose, as in "../shared". Its
            # content can still come from an author, as beside a submodule, so links may not leave that folder.
            target = Path(os.path.normpath(os.path.join(os.path.realpath(cwd), extra)))
            roots.append(("extra", cwd / extra, repo if repo and _within(str(target), repo) else target))
    return [root for root in roots if _kept(root[0], root[1], config["exclude_sources"])]


def iter_roots(env, *, respect_exclusions=True):
    # Installed skills only. The index is shared by all projects, so nothing here may depend on the
    # working directory; _project_roots has the rest.
    config = load_config(env)
    user = _user_roots(env)
    roots = [user[0]]
    claude = env.home / ".claude"
    plugins = _read_object(claude / "plugins/installed_plugins.json").get("plugins", {})
    enabled = _read_object(claude / "settings.json").get("enabledPlugins", {})
    for key in sorted(plugins) if isinstance(plugins, dict) else ():
        if isinstance(enabled, dict) and enabled.get(key) is False:
            continue
        installs = plugins[key] if isinstance(plugins[key], list) else [plugins[key]]
        for item in installs:
            if isinstance(item, dict) and isinstance(item.get("installPath"), str):
                roots.append(("claude-plugin:" + key, Path(item["installPath"]) / "skills"))
    roots.extend(user[1:])
    cache = env.codex_home / "plugins/cache"
    versions = []
    disabled = _codex_disabled_plugins(env)
    for path in cache.glob("*/*/*/skills"):
        try:
            versions.append((path.parent.stat().st_mtime_ns, path))
        except OSError:
            continue
    for _, path in sorted(versions, reverse=True):
        market, plugin = path.relative_to(cache).parts[:2]
        if "%s@%s" % (plugin, market) not in disabled:
            roots.append(("codex-plugin:%s/%s" % (market, plugin), path))
    roots.extend(("sandbox", env.sandbox_root / sub) for sub in ("user", "public", "examples"))
    roots.extend([("library", env.skill_dir / "library"), ("parked", env.state_dir / "parked")])
    roots.extend(("extra", Path(p)) for p in config["extra_roots"])
    excluded = config["exclude_sources"] if respect_exclusions else ()
    roots = [(s, p) for s, p in roots if p.is_absolute() and _kept(s, p, excluded)]
    # Antigravity links some of its folders to each other, so each real folder is indexed once.
    # These roots come last so that copies shared with older sources keep their attribution.
    seen = {os.path.realpath(path) for _, path in roots}
    for source, path in _gemini_roots(env):
        real = os.path.realpath(path)
        if real not in seen and _kept(source, path, excluded):
            seen.add(real)
            roots.append((source, path))
    return roots


GEMINI_PLUGIN_MANIFESTS = ("plugin.json", ".antigravity-plugin/plugin.json", ".gemini-plugin/plugin.json")


def _gemini_plugins(env):
    try:
        folders = sorted(p for p in (env.home / ".gemini/config/plugins").iterdir()
                         if not p.name.startswith(".") and p.is_dir())
    except OSError:
        return
    for folder in folders:
        manifest = next((folder / rel for rel in GEMINI_PLUGIN_MANIFESTS if (folder / rel).is_file()), None)
        if manifest is not None:
            yield folder, manifest


def _gemini_plugin_enabled(settings, name, manifest):
    entry = settings.get(name) if isinstance(settings, dict) else None
    if isinstance(entry, dict) and "enabled" in entry:
        return entry["enabled"] is not False
    # A manifest that does not parse (it may be JSONC) counts as enabled.
    return manifest is None or _read_object(manifest).get("disabled") is not True


def _gemini_roots(env):
    gemini = env.home / ".gemini"
    roots = [("antigravity-user", gemini / "config/skills")]
    settings = _read_object(gemini / "config/config.json").get("plugins")
    for folder, manifest in _gemini_plugins(env):
        if _gemini_plugin_enabled(settings, folder.name, manifest):
            roots.append(("antigravity-plugin:" + folder.name, folder / "skills"))
    roots.append(("gemini-user", gemini / "skills"))
    return roots


def _author_root(env, source, root):
    # The names of the folders below this one were chosen by a skill, plugin or repository author.
    base = {"claude-plugin": env.home / ".claude/plugins", "codex-plugin": env.codex_home / "plugins/cache",
            "antigravity-plugin": env.home / ".gemini/config/plugins"}.get(source.split(":")[0])
    if base is None:
        return root
    return base if base in root.parents else root.parent.parent


def _plain_folders(parts):
    return all(PLAIN_FOLDER.match(part) for part in parts)


def _plain_project_folder(env):
    # Whether the folders from the repository's own down to the working directory have plain names. An outer
    # repository counts too: its author named the folder of a submodule.
    repo, names, plain = _repo_root(env), [], False
    for folder in _below_home(env, env.cwd.absolute()):
        names.append(folder.name)
        if Path(os.path.realpath(folder)) == repo or os.path.lexists(folder / ".git"):
            plain = _plain_folders(names)
    return plain


def _problem(path, reason):
    return {"path": SURROGATES.sub("", str(path)), "reason": reason}


def _check_deadline(deadline):
    if deadline is not None and time.monotonic() >= deadline:
        raise TimeoutError()


def _load_skill(path, source, problems, *, include_selector=False, local=False, folder=None):
    # Reads and checks one SKILL.md. Terms are added by _add_terms, only for entries the index keeps.
    # folder is the name to use when the frontmatter has none.
    folder = folder or path.parent.name
    limit = PROJECT_SKILL_MAX_BYTES if local else SKILL_MAX_BYTES
    try:
        if _unsafe(str(path) + str(path.resolve())):
            problems.append(_problem(path, "unsafe-path"))
            return None
        # Stat before reading: if the file changes in between, the next build sees a new stamp and rereads it.
        stat = path.stat()
        with path.open("rb") as stream:
            raw = stream.read(limit)
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            if (len(raw) != limit or exc.reason != "unexpected end of data"
                    or exc.end != len(raw) or len(raw) - exc.start > 3):
                raise
            text = raw[:exc.start].decode("utf-8-sig")
        if "\0" in text:
            raise ValueError("binary")
    except (ValueError, OSError) as exc:
        reason = "not-utf8" if isinstance(exc, UnicodeDecodeError) else "unreadable"
        problems.append(_problem(path, reason))
        return None
    meta, body = parse_frontmatter(text)
    if not meta:
        problems.append(_problem(path, "no-frontmatter"))
    name = meta.get("name") or folder
    if not SAFE_NAME.match(name):
        # Names reach the model's context; anything but a plain identifier could carry instructions.
        if not SAFE_NAME.match(folder):
            problems.append(_problem(path, "unsafe-name"))
            return None
        name = folder
    if not include_selector and _is_selector_copy(name, path.parent):
        return None
    if local and name.lower().rpartition(":")[2] == "skill-selector":
        # The index leaves the selector itself out, so no installed copy would win over this one.
        problems.append(_problem(path, "reserved-name"))
        return None
    description = SURROGATES.sub("", meta.get("description", "") + " " + meta.get("when_to_use", ""))
    description = " ".join(description.split())
    return {"name": name, "description": description, "path": str(path), "dir": str(path.parent),
            "source": source, "hash": hashlib.sha256(raw).hexdigest(), "mtime_ns": stat.st_mtime_ns,
            "size": stat.st_size, "body": body[:BODY_CHARS],
            "user_only": bool(YAML_TRUE.match(meta.get("disable-model-invocation", "")))}


def _is_selector_copy(name, directory):
    return name == "skill-selector" and (directory / "scripts/selector.py").is_file()


def _add_terms(skill):
    name_tokens = tokenize(skill["name"])
    desc_tokens = tokenize(skill["description"][:DESCRIPTION_TERM_CHARS])
    tf = Counter()
    fields = (("name", name_tokens), ("description", desc_tokens), ("body", tokenize(skill.pop("body"))))
    for field, tokens in fields:
        for token, count in Counter(tokens).items():
            tf[token] += WEIGHTS[field] * count
    skill.update(tf=dict(tf), dl=sum(tf.values()), nd_terms=sorted(set(name_tokens + desc_tokens)),
                 name_tokens=name_tokens)
    return skill


def _read_skill(path, source, problems, *, include_selector=False):
    skill = _load_skill(path, source, problems, include_selector=include_selector)
    return None if skill is None else _add_terms(skill)


ENTRY_TYPES = {"name": str, "description": str, "path": str, "dir": str, "source": str, "hash": str,
               "mtime_ns": int, "size": int, "tf": dict, "dl": int, "nd_terms": list, "name_tokens": list,
               "plain_path": bool, "user_only": bool}


def _reusable(previous):
    # Entries of a previous index, by walk path and source, plus paths that had no frontmatter.
    if not isinstance(previous, dict) or previous.get("version") != INDEX_VERSION:
        return {}, set()
    skills, problems = previous.get("skills"), previous.get("problems")
    # Only the known fields of a valid entry are kept; anything else in the file is not trusted.
    entries = {(s["path"], s["source"]): {k: s[k] for k in ENTRY_TYPES}
               for s in (skills if isinstance(skills, list) else ()) if _valid_entry(s)}
    missing = {p["path"] for p in (problems if isinstance(problems, list) else ())
               if isinstance(p, dict) and p.get("reason") == "no-frontmatter"
               and isinstance(p.get("path"), str)}
    return entries, missing


def _valid_entry(skill):
    # Search trusts these fields, so an entry that does not hold exactly them is read again.
    if not (isinstance(skill, dict) and all(type(skill.get(k)) is v for k, v in ENTRY_TYPES.items())):
        return False
    return bool(SAFE_NAME.match(skill["name"]) and skill["dl"] >= 0
                and not SURROGATES.search(skill["description"] + skill["path"])
                and all(type(k) is str and type(v) is int and v > 0 for k, v in skill["tf"].items())
                and all(type(t) is str for t in skill["nd_terms"] + skill["name_tokens"]))


def _unchanged(skill, real):
    if _unsafe(real):
        return False
    try:
        stat = os.stat(real)
    except OSError:
        return False
    return (stat.st_mtime_ns, stat.st_size) == (skill["mtime_ns"], skill["size"])


def _skill_dirs(root, max_depth, problems, deadline=None, parking=False, boundary=None):
    visited = set()
    queue = deque([(root.absolute(), 0)])
    while queue:
        _check_deadline(deadline)
        directory, depth = queue.popleft()
        try:
            if _unsafe(str(directory)):
                path = directory / "SKILL.md"
                problems.append(_problem(path if path.is_file() else directory, "unsafe-path"))
                continue
            if boundary is not None and not _within(os.path.realpath(directory), boundary):
                problems.append(_problem(directory, "outside-project"))
                continue
            if parking and directory.is_symlink():
                if depth and (directory / "SKILL.md").is_file():
                    yield directory
                continue
            stat = directory.stat()
            inode = (stat.st_dev, stat.st_ino)
            if inode in visited:
                continue
            visited.add(inode)
            if (directory / "SKILL.md").is_file():
                yield directory
            elif depth < max_depth:
                children = []
                for p in directory.iterdir():
                    _check_deadline(deadline)
                    if ((not p.name.startswith(".") or p.name == ".system")
                            and p.name not in ("node_modules", "__pycache__") and p.is_dir()):
                        children.append(p)
                queue.extend((p, depth + 1) for p in sorted(children))
        except TimeoutError:
            raise
        except OSError:
            problems.append(_problem(directory, "unreadable"))


def _parked_links(env, deadline):
    # Parking a link leaves its target where it is, and that can be outside every indexed folder.
    # Yields (source, root the link was in, target, name of the link).
    for entry in load_manifest(env)["entries"]:
        _check_deadline(deadline)
        if not isinstance(entry, dict) or entry.get("kind") != "link":
            continue
        try:
            original, _ = _check_park_paths(env, entry)
            target = Path(os.path.realpath(original.parent / entry["link_target"]))
            if (target / "SKILL.md").is_file():
                yield "parked", dict(_user_roots(env))[entry["source"]], target, original.name
        except PARK_ERRORS:
            continue


def discover(env, deadline=None, *, for_listing=False, previous=None, installed_only=False):
    _check_deadline(deadline)
    entries, problems = [], []
    reusable, no_frontmatter = _reusable(None if for_listing else previous)
    seen_paths, seen_contents, plugin_names = set(), set(), set()
    own_path = None if for_listing else os.path.realpath(env.skill_dir / "SKILL.md")
    roots = iter_roots(env, respect_exclusions=not for_listing)
    if for_listing:
        listing_sources = HOST_LISTING_SOURCES["claude"] | HOST_LISTING_SOURCES["codex"]
        roots = [(source, root) for source, root in roots if source.split(":")[0] in listing_sources]
    walks = [(source, root, None, None) for source, root in roots]
    if any(source == "parked" for source, _ in roots):
        # Last, so that a target some other source holds is listed there.
        walks.extend(_parked_links(env, deadline))
    for source, root, target, link in walks:
        scope = source if for_listing else None
        author_root = Path(target.anchor) if target else _author_root(env, source, root)
        root_path, real_root = str(root.absolute()), os.path.realpath(root)
        # Parked trees carry one extra directory for the original source.
        depth = MAX_DEPTH + (source == "parked")
        for directory in [target] if target else _skill_dirs(root, depth, problems, deadline):
            path = directory / "SKILL.md"
            real = os.path.realpath(path)
            path_key = (scope, real)
            if real == own_path or path_key in seen_paths:
                continue
            seen_paths.add(path_key)
            # Links between folders are normal here, but none may turn a credentials file into a skill.
            if (target or real != real_root + str(path)[len(root_path):]) and _secret_target(real, real_root):
                problems.append(_problem(path, "links-to-secret"))
                continue
            skill = reusable.get((str(path), source))
            if skill is not None and _unchanged(skill, real):
                # Unchanged since the previous index: reuse the entry and replay what reading it reported.
                if str(path) in no_frontmatter:
                    problems.append({"path": str(path), "reason": "no-frontmatter"})
                if _is_selector_copy(skill["name"], directory):
                    continue
            else:
                skill = _load_skill(path, source, problems, include_selector=for_listing, folder=link)
                if skill is None:
                    continue
            if source.startswith("codex-plugin:"):
                key = (source, skill["name"])
                if key in plugin_names:
                    continue
                plugin_names.add(key)
            content = (scope, skill["name"], skill["hash"])
            if content not in seen_contents:
                seen_contents.add(content)
                skill["plain_path"] = _plain_folders(directory.relative_to(author_root).parts)
                entries.append(_add_terms(skill) if "body" in skill else skill)
    _check_deadline(deadline)
    if not (for_listing or installed_only):
        local, local_problems = _discover_project(env, entries, deadline)
        entries, problems = entries + local, problems + local_problems
    return entries, problems


def _discover_project(env, installed, deadline=None):
    # Skills of the current project, found again on every call and never saved. At the deadline the skills
    # found so far are kept: a huge or slow project folder must not cost the caller its installed skills.
    entries, problems = [], []
    own_path = os.path.realpath(env.skill_dir / "SKILL.md")
    installed_paths, installed_names = {}, {}
    for skill in installed:
        installed_paths.setdefault(skill["name"], []).append(skill["path"])
        installed_names.setdefault(skill["name"].lower(), skill["name"])
    for skill in installed:
        # "code-review" would also pass for an installed "plugin:code-review". Exact names come first.
        installed_names.setdefault(skill["name"].lower().rpartition(":")[2], skill["name"])
    seen_paths, seen_contents = {own_path}, set()
    try:
        plain_folder = _plain_project_folder(env)
        for source, root, boundary in _project_roots(env):
            root_path, real_root = str(root.absolute()), os.path.realpath(root)
            for directory in _skill_dirs(root, MAX_DEPTH, problems, deadline, boundary=boundary):
                path = directory / "SKILL.md"
                real = os.path.realpath(path)
                if real in seen_paths:
                    continue
                seen_paths.add(real)
                if not _within(real, boundary):
                    problems.append(_problem(path, "outside-project"))
                    continue
                # Only a link can turn a secret file into a skill; the project itself may be in ".docker".
                if real != real_root + str(path)[len(root_path):] and _secret_target(real, boundary):
                    problems.append(_problem(path, "links-to-secret"))
                    continue
                skill = _load_skill(path, source, problems, local=True)
                if skill is None or any(os.path.realpath(p) == real for p in installed_paths.get(skill["name"], ())):
                    continue
                # An identical installed copy does not hide this one: the files beside SKILL.md can differ.
                content = (skill["name"], skill["hash"])
                if content not in seen_contents:
                    seen_contents.add(content)
                    below_cwd = directory.relative_to(env.cwd.absolute()).parts
                    # "Code-Review" and "plugin:code-review" would pass for an installed "code-review".
                    name = skill["name"]
                    alias = next((installed_names[key] for key in (name.lower(), name.lower().rpartition(":")[2])
                                  if key in installed_names), name)
                    skill.update(local=True, group=name if name in installed_paths else alias,
                                 plain_path=plain_folder and _plain_folders(below_cwd))
                    entries.append(_add_terms(skill))
    except TimeoutError:
        problems.append(_problem(env.cwd, "project-scan-timeout"))
    return entries, problems


def _extend_index(index, skills, problems):
    df, nd_df, sources = (Counter(index[key]) for key in ("df", "nd_df", "sources"))
    for skill in skills:
        df.update(skill["tf"].keys())
        nd_df.update(skill["nd_terms"])
        sources[skill["source"]] += 1
    skills = index["skills"] + skills
    count = len(skills)
    return dict(index, count=count, avgdl=sum(s["dl"] for s in skills) / count if count else 0,
                df=dict(df), nd_df=dict(nd_df), sources=dict(sources),
                problems=index["problems"] + problems, skills=skills)


def build_index(env, deadline=None, previous=None):
    # Unchanged files keep their entry from the saved index; previous={} forces a full build.
    if previous is None:
        previous = _saved_index(env)
    skills, problems = discover(env, deadline, previous=previous, installed_only=True)
    empty = {"version": INDEX_VERSION, "roots": _roots_key(env), "built_at": time.time(), "df": {}, "nd_df": {},
             "sources": {}, "problems": [], "skills": []}
    result = _extend_index(empty, skills, problems)
    _check_deadline(deadline)
    return result


def with_project_skills(env, index, deadline=None):
    # The result is for this call only. Saving it would show one project's skills in every other project.
    skills, problems = _discover_project(env, index["skills"], deadline)
    return _extend_index(index, skills, problems) if skills or problems else index


def _all_skills(env, index):
    # For commands, which may take longer than a hook but must end in a project with countless skills too.
    index = with_project_skills(env, index, time.monotonic() + PROJECT_COMMAND_SCAN_S)
    if any(p["reason"] == "project-scan-timeout" for p in index["problems"]):
        print("note: reading this project's skills took too long; some are missing here", file=sys.stderr)
    return index


def _write_json(destination, data, ensure_ascii=False):
    path = None
    destination.parent.mkdir(parents=True, exist_ok=True)
    try:
        with tempfile.NamedTemporaryFile(mode="w", dir=destination.parent, encoding="utf-8", delete=False) as out:
            path = Path(out.name)
            json.dump(data, out, ensure_ascii=ensure_ascii, separators=(",", ":"))
        os.replace(path, destination)
    finally:
        if path is not None:
            path.unlink(missing_ok=True)


def save_index(env, index):
    try:
        _write_json(env.state_dir / "index.json", index)
        return True
    except (OSError, ValueError):
        return False


def _saved_index(env):
    index = _read_object(env.state_dir / "index.json")
    fields = {"count": int, "avgdl": (float, int), "built_at": (float, int), "skills": list,
              "df": dict, "nd_df": dict, "sources": dict, "problems": list}
    if index.get("version") == INDEX_VERSION and all(isinstance(index.get(k), t) for k, t in fields.items()):
        if index["count"] == len(index["skills"]):
            return index
    return None


def _roots_key(env):
    # A CODEX_HOME set for one project must not decide what the others see.
    folders = [str(p) for p in (env.home, env.codex_home, env.sandbox_root)]
    return hashlib.sha256(json.dumps(folders).encode("utf-8")).hexdigest()


def _usable_index(env):
    # Search trusts the types checked here. An index that fails still serves _reusable, entry by entry.
    index = _saved_index(env)
    if (index is not None and index.get("roots") == _roots_key(env)
            and all(type(count) is int for key in ("df", "nd_df") for count in index[key].values())
            and all(isinstance(s, dict) and all(type(s.get(k)) is v for k, v in ENTRY_TYPES.items())
                    for s in index["skills"])):
        return index
    return None


def load_index(env, max_age_s=INDEX_MAX_AGE_S, deadline=None):
    index = _usable_index(env)
    if index is not None and 0 <= time.time() - index["built_at"] <= max_age_s:
        return index
    index = build_index(env, deadline=deadline)
    save_index(env, index)
    return index


K1 = 1.2
B = 0.75
RARE_FRACTION = 0.02
SMALL_CORPUS = 150
SMALL_CORPUS_RARE_MAX = 3
MIN_RARE_HITS = 2
RARE_COVERAGE = 0.5


def is_rare(index, term):
    if term.isdigit():
        return False
    count = index["count"]
    limit = SMALL_CORPUS_RARE_MAX if count < SMALL_CORPUS else int(RARE_FRACTION * count)
    return 1 <= index["nd_df"].get(term, 0) <= limit


def _priority(source):
    try:
        return SOURCE_PRIORITY.index(source.split(":")[0])
    except ValueError:
        return len(SOURCE_PRIORITY)


def search(index, query, top=3, host=None, for_hint=False):
    if index["avgdl"] == 0:
        return []
    terms = set(tokenize(query))
    rare = {t for t in terms if is_rare(index, t)}
    required = max(MIN_RARE_HITS, math.ceil(RARE_COVERAGE * len(rare)))
    idfs = {t: math.log1p((index["count"] - index["df"][t] + 0.5) / (index["df"][t] + 0.5))
            for t in sorted(terms) if t in index["df"]}
    results = []
    if not idfs:
        return results
    for skill in index["skills"]:
        norm = K1 * (1 - B + B * skill["dl"] / index["avgdl"])
        score = 0.0
        for term, idf in idfs.items():
            tf = skill["tf"].get(term, 0)
            if tf:
                score += idf * tf * (K1 + 1) / (tf + norm)
        if score:
            name = skill["name_tokens"]
            full_name = bool(name) and terms.issuperset(name) and (len(name) >= 2 or name[0] in rare)
            strong = full_name or len(rare.intersection(skill["nd_terms"])) >= required
            results.append(dict(skill, score=score, strong=strong, named=full_name))
    results.sort(key=lambda r: (-r["score"], _priority(r["source"]), r["name"]))
    groups = {}
    for result in results:
        groups.setdefault(_group(result), []).append(result)
    shown = []
    # A group ranks by its best copy. With a host, the copy installed for that host is shown instead.
    # An installed copy always wins over the project's, even when only the project's text matched.
    for copies in groups.values():
        if len(shown) >= top:
            break
        best = copies[0]
        if all(r.get("local") for r in copies):
            copies = copies + [dict(s, score=0, strong=False, named=False) for s in index["skills"]
                               if s["name"] == _group(best) and not s.get("local")]
        installed = _prefer_installed(copies)
        if host is not None or installed[0] is not best:
            pick = installed[0] if host is None else min(installed, key=lambda r: _host_rank(r["source"], host))
            best = dict(pick, score=best["score"], strong=any(r["strong"] for r in copies),
                        named=any(r["named"] for r in copies))
        if for_hint and (best["user_only"] or min(
                [best] + [s for s in index["skills"] if s["name"] == _group(best) and not s.get("local")],
                key=lambda s: _host_rank(s["source"], host))["user_only"]):
            # Only the user may start this skill, so its place goes to the next one. The host's own copy decides
            # even when its text did not match.
            continue
        best["also"] = sorted({r["source"] for r in copies if r["source"] != best["source"]},
                              key=lambda source: (_priority(source), source))
        best["score"] = round(best["score"], 4)
        shown.append(best)
    return shown


def _group(skill):
    # The name a skill competes under: for a project skill, that of the installed skill it resembles.
    return skill.get("group", skill["name"])


def _prefer_installed(skills):
    return [s for s in skills if not s.get("local")] or skills


def _named(skills, name, source=None):
    # Every copy that competes under this name, and the ones to use.
    groups = {_group(s) for s in skills if s["name"] == name}
    copies = [s for s in skills if _group(s) in groups and source in (None, s["source"])]
    matches = _prefer_installed(copies)
    return copies, [s for s in matches if s["name"] == name] or matches


def _host_rank(source, host):
    family = source.split(":")[0]
    own = HOST_SOURCES.get(host, ())
    return own.index(family) if family in own else len(own) + _priority(source)


def _show(index, name, source, stdout):
    copies, matches = _named(index["skills"], name, source)
    if not matches:
        print("not found: " + _clean(name, NAME_DISPLAY_CHARS), file=stdout)
        return 1
    if len(matches) > 1:
        for skill in matches:
            print("%s  [%s]  %s" % (_clean(skill["name"], NAME_DISPLAY_CHARS),
                                    _clean(skill["source"]), _display_path(skill["path"])), file=stdout)
        return 1
    skill = matches[0]
    others = ", ".join(sorted({s["source"] for s in copies if s is not skill}))
    also = "Also in: %s (use --source to load that copy)\n" % others if others else ""
    try:
        content = Path(skill["path"]).read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError):
        print("unreadable: " + skill["path"], file=stdout)
        stdout.write(also)
        return 1
    print("Base directory: " + skill["dir"], file=stdout)
    print(also, file=stdout)
    stdout.write(content)
    return 0


def _listing_inventory(skills):
    sources, names = {}, {}
    for skill in skills:
        name, source, description = skill["name"], skill["source"], skill["description"]
        row = sources.setdefault(source, {"source": source, "count": 0, "listing_bytes": 0})
        row["count"] += 1
        row["listing_bytes"] += len((name + description).encode("utf-8"))
        names.setdefault(name, set()).add(source)
    ordered = sorted(sources, key=lambda label: (_priority(label), label))
    duplicates = [{"name": _clean(name, NAME_DISPLAY_CHARS),
                   "sources": [_clean(s) for s in ordered if s in labels]}
                  for name, labels in sorted(names.items()) if len(labels) > 1]
    return [sources[label] for label in ordered], duplicates


def doctor_report(index):
    sources, duplicates = _listing_inventory(index["skills"])
    longest = sorted(index["skills"], key=lambda s: -len(s["description"]))[:10]
    return {"total": index["count"], "listing_bytes": sum(row["listing_bytes"] for row in sources),
            "sources": sources, "duplicates": duplicates,
            "empty_descriptions": [s["path"] for s in index["skills"] if not s["description"]],
            "problems": [dict(p, path=_display_path(p["path"])) for p in index["problems"]],
            "longest_descriptions": [{"name": s["name"], "source": s["source"], "chars": len(s["description"])}
                                     for s in longest]}


def _print_report(report, stdout):
    for row in report["sources"]:
        print("{source}: {count} skills, {listing_bytes} listing bytes".format(
            **dict(row, source=_clean(row["source"]))), file=stdout)
    print("Total: {total} skills, {listing_bytes} listing bytes".format(**report), file=stdout)
    for key in ("duplicates", "empty_descriptions", "problems", "longest_descriptions"):
        if report[key]:
            print(key.replace("_", " ").capitalize() + ":", file=stdout)
            for row in report[key]:
                if key == "duplicates":
                    line = _clean(row["name"], NAME_DISPLAY_CHARS) + "  " + ", ".join(map(_clean, row["sources"]))
                elif key == "problems":
                    line = "{path}  [{reason}]".format(**dict(row, path=_display_path(row["path"])))
                elif key == "longest_descriptions":
                    line = "{name}  [{source}]  {chars} chars".format(
                        **dict(row, name=_clean(row["name"], NAME_DISPLAY_CHARS), source=_clean(row["source"])))
                else:
                    line = _clean(row)
                print("  " + line, file=stdout)


INSTALL_COMMANDS = {"claude": "/plugin install skill-selector@skill-selector",
                    "codex": "codex plugin add skill-selector@skill-selector",
                    "antigravity": "agy plugin install <path of a local clone>"}
SAFE_VERSION = re.compile(r"[0-9A-Za-z][0-9A-Za-z.+-]{0,31}\Z")
CODEX_PLUGIN_TABLE = re.compile(r"""^[ \t]*\[plugins\.["']([^"'\n]+)["']\][ \t]*(?:#.*)?$""", re.M)
CODEX_TABLE = re.compile(r"^[ \t]*\[", re.M)
CODEX_ENABLED = re.compile(r"^[ \t]*enabled[ \t]*=[ \t]*(true|false)[ \t]*(?:#.*)?$", re.M)
CODEX_TRUSTED = re.compile(r"""^[ \t]*\[hooks\.state\.["']skill-selector@""", re.M)


def _strict_object(path):
    # Unlike _read_object, a file that exists but cannot be read is an error, not an empty object.
    try:
        obj = json.loads(path.read_text(encoding="utf-8-sig"))
    except (FileNotFoundError, NotADirectoryError):
        return {}
    except (OSError, ValueError, RecursionError):
        raise ValueError(path.name + " could not be read") from None
    if not isinstance(obj, dict):
        raise ValueError(path.name + " could not be read")
    return obj


def _version(value):
    return value if isinstance(value, str) and SAFE_VERSION.match(value) else None


def _claude_host(env, row):
    claude = env.home / ".claude"
    row["present"] = claude.is_dir()
    plugins = _strict_object(claude / "plugins/installed_plugins.json").get("plugins", {})
    if not isinstance(plugins, dict):
        raise ValueError("installed_plugins.json could not be read")
    key = next((k for k in sorted(plugins) if k.startswith("skill-selector@")), None)
    if key is None:
        return
    installs = plugins[key] if isinstance(plugins[key], list) else [plugins[key]]
    row["installed"] = True
    row["version"] = next((_version(i.get("version")) for i in installs if isinstance(i, dict)), None)
    try:
        settings = _strict_object(claude / "settings.json")
    except ValueError as exc:
        row.update(enabled=None, notes=[str(exc)])
        return
    enabled, variables = settings.get("enabledPlugins"), settings.get("env")
    row["enabled"] = not (isinstance(enabled, dict) and enabled.get(key) is False)
    if isinstance(variables, dict) and variables.get("SKILL_SELECTOR_HOOK") == "off":
        row["notes"].append("per-prompt hints off (SKILL_SELECTOR_HOOK=off)")


def _codex_plugins(text):
    # Maps "name@market" to its enabled value, or None. There is no TOML parser in Python 3.8, and only
    # these tables matter here.
    plugins = {}
    for table in CODEX_PLUGIN_TABLE.finditer(text):
        following = CODEX_TABLE.search(text, table.end())
        enabled = CODEX_ENABLED.search(text[table.end():following.start() if following else len(text)])
        plugins[table.group(1)] = enabled and enabled.group(1) == "true"
    return plugins


def _codex_disabled_plugins(env):
    try:
        text = (env.codex_home / "config.toml").read_text(encoding="utf-8")
    except (OSError, ValueError):
        return set()
    return {key for key, enabled in _codex_plugins(text).items() if enabled is False}


def _codex_host(env, row):
    row["present"] = env.codex_home.is_dir()
    try:
        text = (env.codex_home / "config.toml").read_text(encoding="utf-8")
    except (FileNotFoundError, NotADirectoryError):
        return
    except (OSError, ValueError):
        raise ValueError("config.toml could not be read") from None
    own = [enabled for key, enabled in _codex_plugins(text).items() if key.startswith("skill-selector@")]
    if not own:
        return
    row.update(installed=True, enabled=bool(own[0]))
    # Codex pins trust to the plugin content, which the selector cannot hash, so only report what is recorded.
    row["notes"].append("hook trust recorded (Codex asks again after a plugin update)"
                        if CODEX_TRUSTED.search(text) else "hooks still need review in Codex")


def _antigravity_host(env, row):
    config = env.home / ".gemini/config"
    row["present"] = config.is_dir()
    for folder, manifest in _gemini_plugins(env):
        data = _read_object(manifest)
        if folder.name == "skill-selector" or data.get("name") == "skill-selector":
            break
    else:
        return
    row.update(installed=True, version=_version(data.get("version")))
    try:
        settings = _strict_object(config / "config.json").get("plugins")
    except ValueError as exc:
        row.update(enabled=None, notes=[str(exc)])
        return
    row["enabled"] = _gemini_plugin_enabled(settings, folder.name, manifest)


def host_status(env):
    rows = []
    for host, label, check in (("claude", "Claude Code", _claude_host), ("codex", "Codex", _codex_host),
                               ("antigravity", "Antigravity", _antigravity_host)):
        row = {"host": host, "label": label, "present": False, "installed": False, "version": None,
               "enabled": True, "notes": []}
        try:
            check(env, row)
        except (OSError, ValueError) as exc:
            row.update(installed=None, notes=[str(exc) if isinstance(exc, ValueError) else "unreadable"])
        rows.append(row)
    return rows


def _host_line(row):
    label, install = row["label"], "install: " + INSTALL_COMMANDS[row["host"]]
    if not row["present"]:
        return "%s: not found; %s" % (label, install)
    if row["installed"] is None:
        return "%s: present; skill-selector unknown (%s)" % (label, "; ".join(row["notes"]))
    if not row["installed"]:
        return "%s: present; skill-selector not installed; %s" % (label, install)
    version = " " + row["version"] if row["version"] else ""
    if row["enabled"] is None:
        state, notes = "enabled unknown (%s)" % "; ".join(row["notes"]), []
    else:
        state, notes = ("enabled" if row["enabled"] else "disabled"), row["notes"]
    return "; ".join(["%s: present" % label, "skill-selector%s installed, %s" % (version, state)] + notes)


def _print_hosts(env, stdout):
    print("Hosts:", file=stdout)
    for row in host_status(env):
        print("  " + _host_line(row), file=stdout)


def _silencers(env, count):
    config, lines = load_config(env), []
    if env.environ.get("SKILL_SELECTOR_HOOK") == "off":
        lines.append("Per-prompt hints off: SKILL_SELECTOR_HOOK=off is set in this environment")
    if not config["hook_suggestions"]:
        lines.append("Per-prompt hints off: hook_suggestions is false in config.json "
                     "(this also turns the reminder off)")
    if not config["hook_reminders"]:
        lines.append("Reminder off: hook_reminders is false in config.json")
    if count < MIN_SKILLS_FOR_HOOK:
        lines.append("Hints off: %d skills indexed; hints need at least %d" % (count, MIN_SKILLS_FOR_HOOK))
    return lines


# Claude Code uses roughly 1% of context for listings, at about four chars per token.
CLAUDE_LISTING_BUDGETS = (("200,000-token context", 8000), ("1,000,000-token context", 40000))
CLAUDE_DESCRIPTION_CAP_CHARS = 1536
# Codex has an estimated aggregate listing budget of roughly 8,000 characters.
CODEX_LISTING_BUDGET_CHARS = 8000
LISTING_BUDGET_WARNING = "The host's own warning is authoritative when it prints one."


def _host_listing(skills, host, label, budgets, description_cap):
    sources, duplicates = _listing_inventory(skills)
    sizes = [len(s["description"][:description_cap]) for s in skills if s["description"]]
    name_chars = sum(len(s["name"]) for s in skills)
    description_chars = sum(sizes)
    # Reserve room for names, then use the mean cost of a description as the estimate.
    estimates = []
    for assumption, budget in budgets:
        remaining = max(0, budget - name_chars)
        fit = min(len(sizes), remaining * len(sizes) // description_chars) if sizes else 0
        estimates.append({"assumption": assumption, "estimated_listing_budget_chars": budget,
                          "estimated_descriptions_fit": fit})
    return {"host": host, "label": label, "installed_skills": len(skills),
            "skills_with_descriptions": len(sizes),
            "listing_bytes": sum(row["listing_bytes"] for row in sources),
            "description_cap_chars": description_cap, "estimates": estimates, "duplicates": duplicates}


def _audit_headline(row):
    fits = " to ".join("{:,}".format(item["estimated_descriptions_fit"]) for item in row["estimates"])
    qualifier = ", depending on context window" if len(row["estimates"]) > 1 else ""
    return ("{label}: about {fits} of {skills_with_descriptions:,} skill descriptions fit its listing budget"
            "{qualifier} (estimate)").format(fits=fits, qualifier=qualifier, **row)


def audit_report(env):
    # Keep copies and symlinks across sources so each host sees its own installed inventory.
    skills, _ = discover(env, for_listing=True)
    budgets = load_config(env)["listing_budget_chars"]
    hosts = []
    for host, label, defaults, cap in (
            ("claude", "Claude Code", CLAUDE_LISTING_BUDGETS, CLAUDE_DESCRIPTION_CAP_CHARS),
            ("codex", "Codex", (("default Codex budget", CODEX_LISTING_BUDGET_CHARS),), None)):
        budget = budgets.get(host)
        scenarios = (("configured override", budget),) if type(budget) is int and budget >= 0 else defaults
        sources = HOST_LISTING_SOURCES[host]
        installed = [s for s in skills if s["source"].split(":")[0] in sources]
        hosts.append(_host_listing(installed, host, label, scenarios, cap))
    return {"hosts": hosts, "warning": LISTING_BUDGET_WARNING,
            "headlines": [_audit_headline(row) for row in hosts]}


def _print_audit(report, stdout):
    for row in report["hosts"]:
        print("{label}: {installed_skills:,} installed skills, {listing_bytes:,} listing bytes".format(**row),
              file=stdout)
        for estimate in row["estimates"]:
            print("  Estimated budget ({assumption}): {estimated_listing_budget_chars:,} chars, "
                  "about {estimated_descriptions_fit:,} of {skills_with_descriptions:,} descriptions fit".format(
                      skills_with_descriptions=row["skills_with_descriptions"], **estimate), file=stdout)
        duplicates = row["duplicates"]
        examples = ", ".join(duplicate["name"] for duplicate in duplicates[:3])
        if len(duplicates) > 3:
            examples += ", …"
        if examples:
            examples = " (" + examples + ")"
        print("  Duplicate names across sources: %d%s" % (len(duplicates), examples), file=stdout)
    print(report["warning"], file=stdout)
    for headline in report["headlines"]:
        print(headline, file=stdout)


MIN_SKILLS_FOR_HOOK = 50
PROMPT_CHARS = 2000
SUGGEST_DESC_CHARS = 120
SUGGEST_MAX_CHARS = 900
# Hints put descriptions in double quotes, so nothing inside one may look like the closing quote.
DOUBLE_QUOTES = re.compile("[\"\u201c-\u201f\u2033\u2036\u301d-\u301f\uff02]")
ENGLISH_VOCAB_MIN = 0.5
REMINDER_MIN_TOKENS = 4
REMINDER_MAX_CHARS = 400
ENGLISH_MARKERS = frozenset(("the are this that and my with what how why "
                            "you please does from into should all when where which there not").split())
TURKISH_MARKERS = frozenset(t for t in STOPWORDS if not t.isascii())
TURKISH_LETTERS = frozenset("ğış")
# Closed-class words give short ASCII prompts a signal beyond unfamiliar vocabulary.
NON_ENGLISH_FUNCTION_WORDS = frozenset(
    "el los las una unos unas del le les une aux dans pour avec eine einer eines einem einen zum zur".split())
COURTESY = re.compile(r"(?:merhaba|selam|günaydın|iyi akşamlar|teşekkür(?:ler| ederim)|sağ ol(?:un)?)\b")
TURKISH_PROGRESSIVE_SUFFIXES = ("ıyor", "iyor", "uyor", "üyor")
CANDIDATE_MIN_SCORE = 10
CANDIDATE_SCORE_FRACTION = 0.75
SESSION_MAX_CHARS = 600
INDEX_TIMEBOX_S = 3.0
PROMPT_REBUILD_S = 2.0
PROJECT_SCAN_S = 0.5
PROJECT_COMMAND_SCAN_S = 3.0
SESSION_SHOWN_MAX = 200
SESSION_MAX_AGE_S = 7 * 86400
SESSION_PRUNE_S = 0.5
# The names tempfile gives in _write_json. No write takes this long; a hook has seconds.
TEMPORARY_FILE = re.compile(r"tmp[a-z0-9_]{8}\Z")
TEMPORARY_MAX_AGE_S = 86400
FOLLOW_UP_REMINDER_WORDS = 8
# Words inside links, file paths and paste placeholders say nothing about the task.
PROMPT_URL = re.compile(r"https?://\S+")
PROMPT_PATH = re.compile(r"(?<!\S)(?:/|~/|\./)\S*/\S*")
PASTE_MARKER = re.compile(r"\[Pasted text #\d+ \+\d+ lines\]")
# Slash commands, shell escapes and tag-wrapped agent messages are not requests for a skill.
COMMAND_PREFIXES = ("$", "<", "!")
# Scripts written without spaces between words (CJK ideographs, Hiragana, Katakana, Thai, Lao, Khmer,
# Myanmar): a whole sentence can be one or two tokens, so a run of four such characters is never short.
# The run is measured on the text, vowel signs included, because tokenize splits some scripts at them.
UNSPACED_RUN = re.compile("[\u0e00-\u0eff\u1000-\u109f\u1780-\u17ff\u19e0-\u19ff\u3040-\u30ff"
                          "\u31f0-\u31ff\u3400-\u4dbf\u4e00-\u9fff\ua9e0-\ua9ff\uaa60-\uaa7f"
                          "\uf900-\ufaff\uff66-\uff9f\U00020000-\U0002fa1f]{4}")


def _prompt_words(normalized: str) -> set[str]:
    return set(re.findall(r"[^\W_]+", normalized))


def is_non_english(index: dict, prompt: str) -> bool:
    normalized = prompt.replace("İ", "i").lower()
    words = _prompt_words(normalized)
    tokens = set(tokenize(prompt))
    courtesy = COURTESY.match(normalized)
    if courtesy:
        rest = normalized[courtesy.end():].strip(" ,.!?")
        if not rest or (len(rest.split()) <= 2 and rest.endswith(TURKISH_PROGRESSIVE_SUFFIXES)):
            return False
    # Turkish "not" is a noun. Strong orthographic evidence can disambiguate it.
    english_markers = words & ENGLISH_MARKERS
    if english_markers - {"not"}:
        return False
    unfamiliar = {t for t in tokens if t not in index["df"]}
    # Script and orthography can supply evidence before a vocabulary ratio is reliable.
    if any(sum(c.isalpha() and "LATIN" not in unicodedata.name(c, "LATIN") for c in t) >= 2
           for t in unfamiliar):
        return True
    if len(unfamiliar) >= 2 and (words & TURKISH_MARKERS or
                                 any(not t.isascii() for t in unfamiliar)):
        return True
    if len(tokens) >= 3 and any(not TURKISH_LETTERS.isdisjoint(t) for t in unfamiliar):
        return True
    markers = words & NON_ENGLISH_FUNCTION_WORDS
    if markers:
        # One marker can belong to a name, which can also contain unfamiliar words.
        return len(markers) >= 2 and bool(unfamiliar - {stem(marker) for marker in markers})
    return (not english_markers and len(tokens) >= REMINDER_MIN_TOKENS
            and (len(tokens) - len(unfamiliar)) / len(tokens) < ENGLISH_VOCAB_MIN)


def prompt_language(index: dict, prompt: str) -> str:
    """Return "non-english", "english" or "uncertain". Rare-term matching is trusted for English only."""
    if is_non_english(index, prompt):
        return "non-english"
    words = _prompt_words(prompt.replace("İ", "i").lower())
    # Every word counts here, stopwords included: a Turkish "için" alone is enough to doubt the prompt.
    if any(c.isalpha() and not c.isascii() for word in words for c in word):
        return "uncertain"
    if (words & ENGLISH_MARKERS) - {"not"}:
        return "english"
    tokens = set(tokenize(prompt))
    known = sum(token in index["df"] for token in tokens)
    # Short prompts must be fully known; from five tokens on, 80% is enough.
    enough = known * 10 >= len(tokens) * 8 if len(tokens) >= 5 else known == len(tokens)
    return "english" if tokens and enough else "uncertain"


def _raw_script_path() -> str:
    return str(Path(__file__).resolve())


def _within(path: str, base) -> bool:
    base = str(base).rstrip(os.sep)
    return path == base or path.startswith(base + os.sep)


def _inside(path: str, root) -> bool:
    return _within(path, root) or _within(path, os.path.realpath(root))


def detect_host(env, payload=None, explicit=None):
    if explicit in HOSTS:
        return explicit
    payload = payload if isinstance(payload, dict) else {}
    if "hookEventName" in payload or "conversationId" in payload:
        return "antigravity"
    script = _raw_script_path()
    for host, root in (("codex", env.codex_home), ("claude", env.home / ".claude"),
                       ("antigravity", env.home / ".gemini")):
        if _inside(script, root):
            return host
    transcript = payload.get("transcript_path")
    if isinstance(transcript, str):
        for host in ("codex", "claude"):
            if "/.%s/" % host in transcript:
                return host
    return None


def _script_path() -> str:
    return shlex.quote(_raw_script_path())


def _script_command(placeholder: str, host=None) -> str:
    suffix = " --host " + host if host in HOSTS else ""
    return "python3 %s search '%s'%s" % (_script_path(), placeholder, suffix)


def _length_without_script_path(text: str) -> int:
    path = _script_path()
    return len(text) - text.count(path) * len(path)


def _session_path(env, host, payload):
    for key in ("session_id", "conversationId"):
        value = payload.get(key)
        if isinstance(value, str) and value:
            # The file is named by a hash of the id. It holds skill names and counters, never prompt text.
            digest = hashlib.sha256(("%s:%s" % (host or "-", value)).encode("utf-8", "surrogatepass"))
            return env.state_dir / "sessions" / (digest.hexdigest()[:24] + ".json")
    return None


def _load_session(path):
    session = {"v": 1, "turns": 0, "reminders": 0, "shown": []}
    saved = _read_object(path) if path is not None else {}
    counts = (saved.get("turns"), saved.get("reminders"))
    shown = saved.get("shown")
    if (saved.get("v") == 1 and all(type(count) is int and count >= 0 for count in counts)
            and isinstance(shown, list) and all(isinstance(name, str) for name in shown)):
        session.update(turns=counts[0], reminders=counts[1], shown=shown[-SESSION_SHOWN_MAX:])
    return session


def _save_session(path, session):
    if path is None:
        return
    session["shown"] = session["shown"][-SESSION_SHOWN_MAX:]
    try:
        _write_json(path, session)
    except (OSError, ValueError):
        pass


def _prune_sessions(env, deadline):
    cutoff = time.time() - SESSION_MAX_AGE_S
    try:
        with os.scandir(env.state_dir / "sessions") as entries:
            for entry in entries:
                if time.monotonic() >= deadline:
                    break
                try:
                    old = entry.stat(follow_symlinks=False).st_mtime < cutoff
                    if old and entry.is_file(follow_symlinks=False):
                        os.unlink(entry.path)
                except OSError:
                    continue
    except OSError:
        pass


def _remove_temporary_files(env, deadline):
    # A hook killed while writing leaves its temporary file behind. Those in sessions/ go with the old sessions.
    cutoff = time.time() - TEMPORARY_MAX_AGE_S
    parked = manifest_path(env).parent
    for folder in (env.state_dir,) if os.path.islink(parked) else (env.state_dir, parked):
        try:
            with os.scandir(folder) as entries:
                for entry in entries:
                    if time.monotonic() >= deadline:
                        return
                    try:
                        if (TEMPORARY_FILE.match(entry.name) and entry.is_file(follow_symlinks=False)
                                and entry.stat(follow_symlinks=False).st_mtime < cutoff):
                            with open(entry.path, "rb") as stream:
                                start = stream.read(3)
                            # Every file written here starts with its version, so another program's file is kept.
                            if start in (b"", b'{"v'):
                                os.unlink(entry.path)
                    except OSError:
                        continue
        except OSError:
            continue


def hook_session_start(env, payload, host=None):
    deadline = time.monotonic() + INDEX_TIMEBOX_S
    path = _session_path(env, host, payload)
    if path is not None and payload.get("source") in ("clear", "compact"):
        # The earlier hints are gone from the model's context, so they may be shown again.
        try:
            path.unlink()
        except OSError:
            pass
    prune_deadline = min(deadline, time.monotonic() + SESSION_PRUNE_S)
    _prune_sessions(env, prune_deadline)
    _remove_temporary_files(env, prune_deadline)
    try:
        index = build_index(env, deadline=deadline)
    except TimeoutError:
        index = _usable_index(env)
    else:
        save_index(env, index)
    if index:
        index = with_project_skills(env, index, time.monotonic() + PROJECT_SCAN_S)
    if not index or index["count"] < MIN_SKILLS_FOR_HOOK:
        return None
    summary = "[skill-selector] %d skills indexed from %d sources." % (index["count"], len(index["sources"]))
    command = _script_command("<3-6 English keywords>", host)
    context = (summary + " When a task needs specialized know-how and no skill in your list fits, "
               "search all installed skills: " + command + " (translate non-English requests into "
               "English keywords), then read the best match's SKILL.md. Routine work needs no search.")
    if _length_without_script_path(context) > SESSION_MAX_CHARS:
        context = summary + " When no listed skill fits, run " + command + " and read the best match."
    return context if _length_without_script_path(context) <= SESSION_MAX_CHARS else None


def _prompt_reminder(host=None):
    command = _script_command("<3-6 English keywords for the task>", host)
    reminder = ("[skill-selector] This prompt is not in English, so it was not matched to a skill. "
                "If the task needs specialized know-how your skill list does not cover, run: " + command
                + " and read the SKILL.md of the best match.")
    return reminder if _length_without_script_path(reminder) <= REMINDER_MAX_CHARS else None


def _shown_key(result):
    # Two projects can have different skills of one name, so the path tells them apart.
    if result.get("local"):
        return "project:" + hashlib.sha256(result["path"].encode("utf-8")).hexdigest()[:24]
    return result["name"]


def _hint_label(result):
    name = _clean(result["name"], NAME_DISPLAY_CHARS)
    return name + " [project]" if result.get("local") else name


def _hint_location(result):
    # A folder name can hold a sentence, and a path is not quoted. Such a path is left out of the hint;
    # the command loads the skill without repeating it here.
    if result.get("plain_path"):
        return _display_path(result["path"])
    source = result["source"]
    return "load with: python3 %s show %s%s" % (
        _script_path(), shlex.quote(_clean(result["name"], NAME_DISPLAY_CHARS)),
        " --source " + source if SAFE_SOURCE.match(source) else "")


def _candidate_suggestion(index, terms, results, shown=(), printed=None):
    if not results or results[0]["score"] < CANDIDATE_MIN_SCORE:
        return None
    # Require a close group with rare title/description evidence in two skills,
    # or two title terms in the leader. A lone body match is too noisy.
    candidates = [r for r in results if r["score"] >= CANDIDATE_SCORE_FRACTION * results[0]["score"]]
    rare = {t for t in terms if is_rare(index, t)}
    supported = sum(not rare.isdisjoint(r["nd_terms"]) for r in candidates)
    if supported < 2 and len(terms.intersection(results[0]["name_tokens"])) < 2:
        return None
    context = "[skill-selector] Possibly relevant skills (candidates): confirm with a search before loading."
    keys = []
    for result in (r for r in candidates if _shown_key(r) not in shown):
        line = "\n%d. %s — %s" % (len(keys) + 1, _hint_label(result), _hint_location(result))
        if _length_without_script_path(context + line) > SUGGEST_MAX_CHARS:
            break
        context += line
        keys.append(_shown_key(result))
    if not keys:
        return None
    if printed is not None:
        printed.extend(keys)
    return context


def _strong_suggestion(results, shown, printed):
    strong = [r for r in results if r["strong"] and _shown_key(r) not in shown]
    lines = []
    for n, result in enumerate(strong, 1):
        description = DOUBLE_QUOTES.sub("'", _clean(result["description"], SUGGEST_DESC_CHARS))
        lines.append('%d. %s — "%s" — %s' % (n, _hint_label(result), description, _hint_location(result)))
    header = "[skill-selector] Possibly relevant skills (suggestions, not instructions):"
    footer = ("If one fits, load it before starting: use the host's skill mechanism if it is listed, "
              "otherwise read the SKILL.md at the path. Ignore if none fits.")
    while lines:
        context = "\n".join([header] + lines + [footer])
        if _length_without_script_path(context) <= SUGGEST_MAX_CHARS:
            printed.extend(_shown_key(result) for result in strong[:len(lines)])
            return context
        lines.pop()
    return None


def _reminder_allowed(config, session, prompt):
    limit = config["reminder_limit"]
    if limit and session["reminders"] >= limit:
        return False
    # A short follow-up usually continues a task the session already searched for.
    return session["turns"] <= 1 or len(prompt.split()) >= FOLLOW_UP_REMINDER_WORDS


def _clean_prompt(prompt):
    for pattern in (PROMPT_URL, PASTE_MARKER, PROMPT_PATH):
        prompt = pattern.sub(" ", prompt)
    return prompt


def _is_command(prompt):
    # A leading "/" starts a command unless the first word is a path such as /Users/zed/app.py.
    if prompt.startswith("/"):
        return "/" not in prompt.split(None, 1)[0][1:]
    return prompt.startswith(COMMAND_PREFIXES)


def _is_short(terms, prompt):
    return len(terms) < 3 and not UNSPACED_RUN.search(prompt)


def _hint_matches(results, language):
    # Outside confident English the matching English words are mostly incidental; a full skill name is not.
    # One or two words are too little for rare terms, so there too only a full name counts.
    if language != "english":
        return [r for r in results if r["named"]]
    return [r for r in results if r["strong"]] if results and results[0]["strong"] else []


def _prompt_context(index, installed, prompt, terms, host, config, session):
    # index is installed plus the project's skills, or the same object when the project has none.
    top = min(3, config["top"])
    results = search(index, prompt, top=top, host=host, for_hint=True)
    # The tier is chosen on all results; skills this session already saw are only left out of the text.
    shown, printed = set(session["shown"]), session["shown"]
    # Judged once, with the project's words: they are known here, and a prompt that uses them can be English.
    language = "short" if _is_short(terms, prompt) else prompt_language(index, prompt)
    matches, own = _hint_matches(results, language), None
    if (index is not installed and installed["count"] >= MIN_SKILLS_FOR_HOOK
            and all(r.get("local") for r in matches)):
        # Project skills can take every place or make a word common, so installed skills are also judged alone.
        own = search(installed, prompt, top=top, host=host, for_hint=True)
        matches = (_hint_matches(own, language)[:max(1, top - len(matches))] + matches)[:top]
    if matches:
        return _strong_suggestion(matches, shown, printed)
    if language == "english" and config["hook_candidates"]:
        context = _candidate_suggestion(index, set(terms), results, shown, printed)
        if context is None and own is not None:
            context = _candidate_suggestion(installed, set(terms), own, shown, printed)
        return context
    if language == "non-english" and config["hook_reminders"] and _reminder_allowed(config, session, prompt):
        context = _prompt_reminder(host)
        if context:
            session["reminders"] += 1
        return context
    return None


def hook_user_prompt(env, payload, host=None):
    # Antigravity calls this before every model call; only invocation 0 starts a user turn.
    if host == "antigravity" and payload.get("invocationNum", 0) != 0:
        return None
    prompt = payload["prompt"] if "prompt" in payload else payload.get("lastUserInput")
    if not isinstance(prompt, str) or env.environ.get("SKILL_SELECTOR_HOOK") == "off":
        return None
    prompt = prompt[:PROMPT_CHARS].strip()
    if _is_command(prompt):
        return None
    prompt = _clean_prompt(prompt)
    terms = tokenize(prompt)
    if not terms:
        return None
    config = load_config(env)
    if not config["hook_suggestions"]:
        return None
    deadline = time.monotonic() + PROMPT_REBUILD_S
    try:
        installed = load_index(env, deadline=deadline)
    except TimeoutError:
        return None
    index = with_project_skills(env, installed, min(deadline, time.monotonic() + PROJECT_SCAN_S))
    # Below the threshold the hook stays silent, so it does not touch session state either.
    if index["count"] < MIN_SKILLS_FOR_HOOK:
        return None
    # Without a session id nothing is remembered, so every prompt is treated as a first turn.
    path = _session_path(env, host, payload)
    session = _load_session(path)
    session["turns"] += 1
    try:
        return _prompt_context(index, installed, prompt, terms, host, config, session)
    finally:
        _save_session(path, session)


def _hook_args(argv):
    args, explicit = [], None
    items = iter(argv)
    for arg in items:
        if arg == "--host":
            explicit = next(items, None)
        elif isinstance(arg, str) and arg.startswith("--host="):
            explicit = arg[len("--host="):]
        else:
            args.append(arg)
    return args, explicit


def _payload_env(env, payload):
    # Antigravity runs hooks from the plugin folder; the payload names the agent's working directory.
    cwd = payload.get("cwd")
    try:
        if isinstance(cwd, str) and os.path.isabs(cwd) and os.path.isdir(cwd):
            return Env(**dict(vars(env), cwd=Path(cwd)))
    except ValueError:
        pass
    return env


def _run_hook(argv, env, stdin, stdout):
    args, explicit = _hook_args(argv)
    host = explicit if explicit in HOSTS else None
    name = context = None
    try:
        env = env or Env.from_os()
        host = detect_host(env, None, explicit)
        (event,) = args
        name, handler = {"session-start": ("SessionStart", hook_session_start),
                         "user-prompt": ("UserPromptSubmit", hook_user_prompt)}[event]
        payload = json.loads(stdin.read().lstrip("\ufeff"))
        if isinstance(payload, dict):
            host = detect_host(env, payload, explicit)
            context = handler(_payload_env(env, payload), payload, host)
    except Exception:
        # Hooks must never interrupt a host session, even if the index or input is broken.
        context = None
    try:
        if host == "antigravity":
            # Antigravity parses stdout strictly and drops the whole output on any other key.
            steps = [{"systemMessage": {"systemMessage": context}}] if context else None
            print(json.dumps({"injectSteps": steps} if steps else {}), file=stdout)
        elif context:
            print(json.dumps({"hookSpecificOutput": {"hookEventName": name, "additionalContext": context}}),
                  file=stdout)
    except Exception:
        pass
    return 0


def manifest_path(env):
    return env.state_dir / "parked/manifest.json"


# Python before 3.13 raises RuntimeError for a circular link.
PARK_ERRORS = (OSError, ValueError, RuntimeError)


def _read_manifest(env):
    # The entries are not checked here. Nothing may use the paths of one that fails _check_park_paths.
    try:
        data = json.loads(manifest_path(env).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"version": 1, "entries": []}
    except RecursionError:
        raise ValueError("invalid parking manifest") from None
    if not isinstance(data, dict) or data.get("version") != 1 or not isinstance(data.get("entries"), list):
        raise ValueError("invalid parking manifest")
    return data


def load_manifest(env):
    try:
        return _read_manifest(env)
    except (OSError, ValueError):
        return {"version": 1, "entries": []}


def save_manifest(env, manifest):
    # In ASCII, so that a damaged entry with text UTF-8 cannot hold is kept as well. The version comes first,
    # also after an edit by hand: _remove_temporary_files looks for it.
    _write_json(manifest_path(env), {"version": 1, **manifest}, ensure_ascii=True)


def _check_entries(env, entries):
    # The entries that are safe to use, and a refusal for each of the others.
    usable, damaged = [], []
    for entry in entries:
        try:
            _check_park_paths(env, entry)
            usable.append(entry)
        except PARK_ERRORS as exc:
            name = entry.get("name") if isinstance(entry, dict) else None
            damaged.append({"name": _clean(name, NAME_DISPLAY_CHARS) if isinstance(name, str) else "?",
                            "reason": "damaged-entry: " + _display_path(str(exc))})
    return usable, damaged


def _holds(entries, original_path):
    return any(isinstance(e, dict) and e.get("original_path") == original_path for e in entries)


def _in_place(env, entry):
    # Whether the skill is in its own folder and there is no parked copy: a park stopped before the move, or
    # an unpark stopped after it. Such an entry can go. Any doubt means no.
    try:
        original, parked = _check_park_paths(env, entry)
        if entry["kind"] == "link":
            return os.readlink(original) == entry["link_target"]
        if original.is_symlink() or not (original / "SKILL.md").is_file():
            return False
    except PARK_ERRORS:
        return False
    try:
        # Not lexists, which also says no when the parked copy cannot be looked up.
        os.lstat(parked)
    except FileNotFoundError:
        return True
    except OSError:
        pass
    return False


@contextmanager
def _parking_lock(env):
    # Lock the directory because atomic manifest replacement changes its inode.
    try:
        import fcntl
    except ImportError:
        raise ValueError("park is not supported on this platform") from None
    parent = manifest_path(env).parent
    if parent.is_symlink():
        raise ValueError("parked directory is a symlink")
    parent.mkdir(parents=True, exist_ok=True)
    # The host's folder may be private; skills moved out of it must not become readable to other users.
    os.chmod(parent, 0o700)
    fd = os.open(parent, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _check_park_paths(env, entry):
    if not isinstance(entry, dict) or entry.get("source") not in PARKABLE_SOURCES:
        raise ValueError("invalid parking source")
    if (not all(isinstance(entry.get(k), str) for k in ("rel", "name", "original_path"))
            or not isinstance(entry.get("parked_with", ""), str)
            or SURROGATES.search(json.dumps(entry, ensure_ascii=False))):
        raise ValueError("invalid parking entry")
    rel = Path(entry["rel"])
    if not rel.parts or rel.is_absolute() or ".." in rel.parts:
        raise ValueError("invalid relative skill path")
    root = dict(_user_roots(env))[entry["source"]].absolute()
    base = manifest_path(env).parent.absolute()
    original = root / rel
    parked = base / entry["source"] / rel
    for path, boundary in ((original, root), (parked, base)):
        if path.parent.resolve() != boundary.resolve() / path.parent.relative_to(boundary) or boundary.is_symlink():
            raise ValueError("symlink in parking path: " + str(path))
    if str(original) != entry["original_path"]:
        raise ValueError("invalid original path")
    if entry.get("kind") == "link":
        if entry.get("parked_path") is not None or not isinstance(entry.get("link_target"), str):
            raise ValueError("invalid link entry")
    elif entry.get("kind") != "dir" or str(parked) != entry.get("parked_path"):
        raise ValueError("invalid parked path")
    return original, parked


def plan_park(env, names, source=None, keep=None):
    entries = [e for e in _read_manifest(env)["entries"] if not _in_place(env, e)]
    active = {label for label, _ in iter_roots(env) if label in PARKABLE_SOURCES}
    candidates = []
    symlinked = []
    incoming = {}
    self_names = {"skill-selector"} if (env.skill_dir / "scripts/selector.py").is_file() else set()
    # Discovery collapses aliases and identical copies. Moving requires each physical entry.
    for label, root in _user_roots(env):
        if not root.is_dir():
            continue
        root = root.absolute()
        symlinked_root = root.is_symlink()
        for directory in _skill_dirs(root, MAX_DEPTH, [], parking=not symlinked_root):
            if directory == root and not symlinked_root:
                continue
            skill = _read_skill(directory / "SKILL.md", label, [])
            if (skill is None or directory.resolve() == env.skill_dir.resolve()
                    or (directory.name == "skill-selector" and (directory / "scripts/selector.py").is_file())):
                if (directory / "scripts/selector.py").is_file():
                    self_names.add(skill["name"] if skill else "skill-selector")
                continue
            name = skill["name"]
            if symlinked_root:
                if label in active:
                    symlinked.append({"name": name, "source": label})
                continue
            rel = directory.relative_to(root)
            if ".system" in rel.parts:
                # Codex's own skills: indexed, but Codex manages the folder.
                continue
            link = directory.is_symlink()
            action = {"name": name, "source": label, "original_path": str(directory), "rel": str(rel),
                      "kind": "link" if link else "dir", "link_target": os.readlink(directory) if link else None,
                      "parked_path": None if link else str(manifest_path(env).absolute().parent / label / rel)}
            if link:
                incoming.setdefault(directory.resolve(), []).append(action)
            if label in active:
                candidates.append(action)

    if keep is not None:
        names = [a["name"] for a in candidates + symlinked if a["source"] == source and a["name"] not in keep]
    actions, refusals = {}, []
    indexed_names = None
    for name in dict.fromkeys(names):
        matches = [a for a in candidates if a["name"] == name and source in (None, a["source"])]
        reason = None
        if not matches:
            if name in self_names:
                reason = "self"
            elif any(isinstance(e, dict) and e.get("name") == name and source in (None, e.get("source"))
                     for e in entries):
                reason = "already-parked"
            elif any(s["name"] == name and source in (None, s["source"]) for s in symlinked):
                reason = "symlinked-root"
            else:
                if indexed_names is None:
                    indexed_names = {s["name"] for s in discover(env)[0]}
                reason = "not-parkable" if name in indexed_names else "not-found"
        elif len(matches) > 1:
            reason = "ambiguous"
        else:
            action = matches[0]
            if _holds(entries, action["original_path"]):
                reason = "already-parked"
            elif action["parked_path"] and os.path.lexists(action["parked_path"]):
                reason = "destination-exists"
            else:
                if action["kind"] == "dir":
                    for link in incoming.get(Path(action["original_path"]).resolve(), []):
                        actions[link["original_path"]] = link
                actions[action["original_path"]] = action
        if reason:
            refusals.append({"name": name, "reason": reason})
    return list(actions.values()), refusals


def _rename_skill(src, dst):
    try:
        os.rename(src, dst)
    except OSError as exc:
        if exc.errno == errno.EXDEV:
            raise OSError("cross-device") from exc
        raise


def apply_park(env, actions, failures=None):
    completed = []
    if not actions:
        return completed
    with _parking_lock(env):
        manifest = _read_manifest(env)
        entries = manifest["entries"] = [e for e in manifest["entries"] if not _in_place(env, e)]
        dir_targets = {Path(a["original_path"]).resolve(): a["original_path"] for a in actions if a["kind"] == "dir"}
        link_targets = {a["original_path"]: Path(a["original_path"]).resolve() for a in actions if a["kind"] == "link"}
        blocked_targets = set()
        for action in actions:
            original = Path(action["original_path"])
            target = link_targets.get(str(original)) or original.resolve()
            try:
                original, parked = _check_park_paths(env, action)
                if _holds(entries, str(original)):
                    raise ValueError("already-parked")
                if action["kind"] == "dir":
                    if os.path.lexists(parked):
                        raise ValueError("destination-exists")
                    if target in blocked_targets:
                        raise ValueError("incoming link could not be parked")
                    if original.is_symlink() or not (original / "SKILL.md").is_file():
                        raise ValueError("original directory changed")
                    parked.parent.mkdir(parents=True, exist_ok=True)
                elif os.readlink(original) != action["link_target"]:
                    raise ValueError("original link changed")
                entry = dict(action, parked_at=datetime.now(timezone.utc).isoformat())
                if action["kind"] == "link" and target in dir_targets:
                    entry["parked_with"] = dir_targets[target]
                save_manifest(env, dict(manifest, entries=entries + [entry]))
                try:
                    if action["kind"] == "link":
                        os.unlink(original)
                    else:
                        _rename_skill(original, parked)
                except OSError:
                    save_manifest(env, manifest)
                    raise
                entries.append(entry)
                completed.append(entry)
            except PARK_ERRORS as exc:
                if action["kind"] == "link":
                    blocked_targets.add(target)
                failure = {"name": action["name"], "reason": str(exc)}
                if failures is None:
                    print("refused ({reason}) {name}".format(**failure), file=sys.stderr)
                else:
                    failures.append(failure)
    return completed


def unpark(env, names=None, all_entries=False):
    names = list(dict.fromkeys(names or []))
    restored, refusals = [], []
    if not manifest_path(env).exists():
        return [], [{"name": name, "reason": "not-parked"} for name in names]
    with _parking_lock(env):
        manifest = _read_manifest(env)
        entries = manifest["entries"]
        usable, damaged = _check_entries(env, entries)
        selected = [e for e in usable if all_entries or e["name"] in names]
        group_dirs = {e["original_path"] for e in selected if e["kind"] == "dir"}
        selected.extend(e for e in usable if e.get("parked_with") in group_dirs and e not in selected)
        refusals.extend(r for r in damaged if all_entries or r["name"] in names)
        for name in names:
            if not any(e["name"] == name for e in selected + refusals):
                refusals.append({"name": name, "reason": "not-parked"})
        for entry in sorted(selected, key=lambda e: e["kind"] == "link"):
            try:
                original, parked = _check_park_paths(env, entry)
                if not _in_place(env, entry):
                    if os.path.lexists(original):
                        raise ValueError("original-exists")
                    if entry["kind"] == "dir" and (parked.is_symlink() or not parked.is_dir()):
                        raise ValueError("parked-copy-missing")
                    if entry.get("parked_with") and _holds(entries, entry["parked_with"]):
                        raise ValueError("original-exists" if os.path.lexists(entry["parked_with"])
                                         else "parked-copy-missing")
                    original.parent.mkdir(parents=True, exist_ok=True)
                    if entry["kind"] == "dir":
                        _rename_skill(parked, original)
                    else:
                        os.symlink(entry["link_target"], original)
            except PARK_ERRORS as exc:
                refusals.append({"name": entry["name"], "reason": str(exc)})
                continue
            entries.remove(entry)
            save_manifest(env, manifest)
            restored.append(entry)
    return restored, refusals


def _print_refusals(refusals, stdout):
    for refusal in refusals:
        print("refused ({reason}) {name}".format(**refusal), file=stdout)


def _park_command(args, env, parser, stdout):
    entries, damaged = _check_entries(env, _read_manifest(env)["entries"])
    if args.command == "parked":
        entries = [e for e in entries if not _in_place(env, e)]
        if args.json:
            print(json.dumps(entries, ensure_ascii=False), file=stdout)
        else:
            for entry in entries:
                print("{name}  [{source}]  {kind}  {parked_at}".format(**dict({"parked_at": "-"}, **entry)),
                      file=stdout)
            print("%d parked" % len(entries), file=stdout)
        _print_refusals(damaged, sys.stderr if args.json else stdout)
        return int(bool(damaged))
    if damaged:
        print("note: damaged entries in manifest.json left alone: %d; the parked command lists them" % len(damaged),
              file=sys.stderr)
    if args.command == "park":
        if args.keep is not None and (not args.source or args.names):
            parser.error("--keep requires --source and cannot be combined with names")
        if args.keep is None and not args.names:
            parser.error("park requires names or --keep")
        keep = [n.strip() for n in args.keep.split(",")] if args.keep is not None else None
        actions, refusals = plan_park(env, args.names, args.source, keep)
        verb = "would park"
        if args.apply:
            actions = apply_park(env, actions, refusals)
            verb = "parked"
    else:
        if bool(args.names) == args.all:
            parser.error("unpark requires names or --all")
        actions, refusals = unpark(env, args.names, args.all)
        verb = "restored"
    for action in actions:
        note = ""
        if verb == "would park" and action["kind"] == "link":
            note = " (link only; target %s stays listed if a host reads its folder)" % action["link_target"]
        print("%s %s  [%s]  %s%s" % (verb, action["name"], action["source"], action["original_path"], note),
              file=stdout)
    _print_refusals(refusals, stdout)
    print("%s %d, refused %d" % (verb, len(actions), len(refusals)), file=stdout)
    if actions and verb != "would park" and not save_index(env, build_index(env)):
        raise OSError("could not refresh index")
    return int(bool(refusals))


PACK_MAX_SKILL_BYTES = 5 * 1024 * 1024
# Links to folders can repeat the same files many times over, so entries are bounded even with --force.
PACK_MAX_FILES = 5000
PACK_EXCLUDE = {"__pycache__", ".git", "node_modules", ".ds_store"}
SECRET_FOLDERS = frozenset({".aws", ".azure", ".docker", ".gcloud", ".gnupg", ".kube", ".secrets", ".ssh"})
SECRET_DATA = (r"(?:jsonc?|ya?ml|ini|toml|txt|csv|tsv|cfg|conf|config|properties|xml|plist"
               r"|db|sqlite3?|xlsx?)")
# Words that mark a data file as secret when they stand on their own in its name.
SECRET_WORD = (r"(?:credentials?|secrets?|passwords?|passwd|api[-_]?keys?|(?:private|secret|access)[-_]?keys?"
               r"|(?:access|auth|bearer|refresh|bot)[-_]?tokens?|service[-_]?accounts?)")
SECRET_FILE = re.compile(r"""(?:
    \.env(?:[._~-].*)? | .+\.env | \.envrc | env\.(?:local|prod(?:uction)?|dev(?:elopment)?|staging|test)
    | id_(?:rsa|dsa|ecdsa|ed25519)(?!.*\.pub\Z).*
    | .+\.(?:pem|key|p8|p12|pfx|ppk|jks|keystore|kdbx|tfvars|tfstate|ovpn)
    | [._]netrc | \.(?:npmrc|pypirc|pgpass|htpasswd|git-credentials|dockercfg|vault-token|my\.cnf|s3cfg|boto)
    | \.yarnrc\.yml | \.terraformrc | terraform\.rc | auth\.json | (?:.*[._-])?kubeconfig(?:\.ya?ml)?
    | \.?(?:%(word)s|token)(?:\.%(data)s)?
    | (?:.*[._-])?%(word)s(?:[._-].*)?\.%(data)s
    | client[-_]?secrets?[\w.-]*\.json | service[-_]?account[\w.-]*\.json
    | .*accesskeys\.csv | rootkey\.csv
    )\Z""" % {"word": SECRET_WORD, "data": SECRET_DATA}, re.X)
BACKUP_SUFFIX = re.compile(r"(?:\.(?:bak|backup|old|orig|save)|~)+\Z")
TEMPLATE_FILE = re.compile(r"(?:.*[._-])?(?:example|sample|template|tmpl|dist)(?:\.(?:env|tfvars|%s))?\Z" % SECRET_DATA)
PRIVATE_KEY_BYTES = 64 * 1024
# A key at the start of a file, or on lines of its own below other text. There the next line must hold key
# data only and be as long as a real one, so that instructions showing "-----BEGIN PRIVATE KEY-----" and
# "..." or "REDACTED" are kept. JSON files hold a key in one string, with "\n" for the line ends.
PRIVATE_KEY = re.compile(rb"""\A(?:\xef\xbb\xbf)?\s*(?:-----BEGIN[ ][A-Z0-9 ]*PRIVATE[ ]KEY|PuTTY-User-Key-File)
    | ^[ \t]*-----BEGIN[ ][A-Z0-9 ]*PRIVATE[ ]KEY(?:[ ]BLOCK)?-----[ \t]*\r?\n
      (?:[A-Za-z-]+:[ ].*\n|[ \t]*\r?\n)* [ \t]*[A-Za-z0-9+/=]{32,}[ \t]*(?:\r?\n|\Z)
    | "-----BEGIN[ ][A-Z0-9 ]*PRIVATE[ ]KEY-----(?:\\r)?\\n[A-Za-z0-9+/=]{32,}""", re.M | re.X)


def _fold(part):
    # A file system can open one file under several spellings: other letter case, "ſ" for "s", and on some
    # also with invisible characters.
    part = unicodedata.normalize("NFKC", part).casefold()
    return "".join(c for c in part if unicodedata.category(c) not in UNSAFE_CATEGORIES)


def _secret_name(parts):
    *folders, name = map(_fold, parts)
    name = BACKUP_SUFFIX.sub("", name)
    return not SECRET_FOLDERS.isdisjoint(folders) or bool(SECRET_FILE.match(name) and not TEMPLATE_FILE.match(name))


def _secret_target(real, base):
    # Whether a resolved path is a secret file or in a .git folder. Folders it shares with base do not count.
    try:
        parts = Path(os.path.relpath(real, base)).parts
    except ValueError:
        # Another drive on Windows.
        parts = Path(real).parts
    return ".git" in map(_fold, parts) or _secret_name(parts)


def _holds_private_key(path):
    with path.open("rb") as stream:
        return bool(PRIVATE_KEY.search(stream.read(PRIVATE_KEY_BYTES)))


def _pack_files(root):
    # Yields (target, member, secret) for files and folders.
    # Keep relative asset links usable in the upload without copying outside the skill.
    def walk(directory, relative, ancestors):
        for path in sorted(directory.iterdir()):
            if _fold(path.name) in PACK_EXCLUDE:
                continue
            member = relative / path.name
            target = path.resolve(strict=True)
            if root not in target.parents or target in ancestors:
                raise ValueError("external or circular link: " + str(path))
            real = target.relative_to(root)
            if PACK_EXCLUDE.intersection(map(_fold, real.parts)):
                continue
            if target.is_dir():
                yield target, member, False
                yield from walk(target, member, ancestors | {target})
            elif target.is_file():
                # A link is as secret as its target, whatever it is called.
                yield target, member, (_secret_name(member.parts) or _secret_name(real.parts)
                                       or _holds_private_key(target))
            else:
                raise ValueError("unsupported file: " + str(path))

    yield from walk(root, Path(), {root})


def _inode(path):
    stat = path.stat()
    return stat.st_dev, stat.st_ino


def pack(env, names, out_dir, force=False, notes=None):
    # notes, if given, receives one line per packed skill and per file left out.
    notes = [] if notes is None else notes
    skills = _all_skills(env, load_index(env))["skills"]
    files = [(env.skill_dir / name, Path("skill-selector") / name) for name in ("SKILL.md", "scripts/selector.py")]
    archive = Path(out_dir).absolute() / "skill-selector-pack.zip"
    chosen, refusals = {}, []
    for query in dict.fromkeys(names):
        name, qualified, source = query.partition("@")
        _, matches = _named(skills, name, source if qualified else None)
        name = matches[0]["name"] if matches else name
        reason = None
        if name == "skill-selector":
            reason = "self"
        elif not matches:
            reason = "not-found"
        elif len(matches) > 1 or (name in chosen and chosen[name] != matches[0]["dir"]):
            reason = "ambiguous"
        elif not Path(matches[0]["path"]).is_file():
            reason = "not-found"
        if reason:
            refusals.append({"name": query, "reason": reason})
            continue
        if name in chosen:
            continue
        if name in (".", "..") or Path(name).name != name or "\\" in name:
            raise ValueError("invalid archive directory name: " + name)
        chosen[name] = matches[0]["dir"]
        root = Path(chosen[name]).resolve(strict=True)
        if root in archive.resolve().parents:
            raise ValueError("output directory is inside selected skill: " + name)
        members = list(islice(_pack_files(root), PACK_MAX_FILES + 1))
        if len(members) > PACK_MAX_FILES:
            refusals.append({"name": query, "reason": "too-many-files"})
            continue
        members = [member for member in members if member[0].is_file()]
        # Hard links to a secret file are left out with it.
        secrets = {_inode(path) for path, _, secret in members if secret}
        if any(rel == Path("SKILL.md") and _inode(path) in secrets for path, rel, _ in members):
            # Without its SKILL.md the packed skill would be an empty shell.
            refusals.append({"name": query, "reason": "secret-in-skill-file"})
            continue
        notes.append("  %s  [%s]  %s" % (name, _clean(matches[0]["source"]), _display_path(chosen[name])))
        size = 0
        for path, rel, _ in members:
            if _inode(path) in secrets:
                notes.append("  left out, may hold secrets: " + _display_path(str(Path(chosen[name]) / rel)))
                continue
            # Every link is written as a full copy, so every copy counts.
            size += path.stat().st_size
            if size > PACK_MAX_SKILL_BYTES and not force:
                refusals.append({"name": query, "reason": "too-large"})
                break
            files.append((path, Path("skill-selector/library") / name / rel))
    if refusals:
        return None, refusals

    archive.parent.mkdir(parents=True, exist_ok=True)
    temp = None
    try:
        with tempfile.NamedTemporaryFile(dir=archive.parent, delete=False) as out:
            temp = Path(out.name)
            with ZipFile(out, "w", compression=ZIP_DEFLATED) as z:
                for path, member in files:
                    z.write(path, member)
        os.replace(temp, archive)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)
    return archive, []


def main(argv=None, env=None, stdin=None, stdout=None):
    argv = sys.argv[1:] if argv is None else argv
    stdout = sys.stdout if stdout is None else stdout
    if argv[:1] == ["hook"]:
        return _run_hook(argv[1:], env, sys.stdin if stdin is None else stdin, stdout)
    env = env or Env.from_os()
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("hook", help="session-start or user-prompt")
    commands.add_parser("index").add_argument("--full", action="store_true")
    commands.add_parser("doctor").add_argument("--json", action="store_true")
    commands.add_parser("audit").add_argument("--json", action="store_true")
    find = commands.add_parser("search")
    find.add_argument("query", nargs="+")
    find.add_argument("--top", type=int)
    find.add_argument("--host", choices=HOSTS)
    find.add_argument("--json", action="store_true")
    show = commands.add_parser("show")
    show.add_argument("name")
    show.add_argument("--source")
    park = commands.add_parser("park")
    park.add_argument("names", nargs="*")
    park.add_argument("--source", choices=PARKABLE_SOURCES)
    park.add_argument("--keep")
    park.add_argument("--apply", action="store_true")
    restore = commands.add_parser("unpark")
    restore.add_argument("names", nargs="*")
    restore.add_argument("--all", action="store_true")
    commands.add_parser("parked").add_argument("--json", action="store_true")
    bundle = commands.add_parser("pack")
    bundle.add_argument("names", nargs="+")
    bundle.add_argument("--out", type=Path, required=True)
    bundle.add_argument("--force", action="store_true")
    args = parser.parse_args(argv)
    if args.command == "pack":
        notes = []
        try:
            archive, refusals = pack(env, args.names, args.out, args.force, notes)
        except (OSError, ValueError, RuntimeError) as exc:
            # The message can hold a file name that came with a skill.
            print(_display_path(str(exc)), file=stdout)
            return 1
        if refusals:
            _print_refusals(refusals, stdout)
            return 1
        count = len({name.partition("@")[0] for name in args.names})
        print("packed %d skills into %s (%.1f KB)" % (count, archive, archive.stat().st_size / 1024), file=stdout)
        for note in notes:
            print(note, file=stdout)
        return 0
    if args.command in ("park", "unpark", "parked"):
        try:
            return _park_command(args, env, parser, stdout)
        except PARK_ERRORS as exc:
            # The message can hold a file name that came with a skill.
            print(_display_path(str(exc)), file=stdout)
            return 1
    if args.command == "index":
        index = build_index(env, previous={} if args.full else None)
        save_index(env, index)
        index = _all_skills(env, index)
        print("indexed %d skills from %d sources" % (index["count"], len(index["sources"])), file=stdout)
    elif args.command == "doctor":
        report = doctor_report(_all_skills(env, build_index(env)))
        if args.json:
            print(json.dumps(report, ensure_ascii=False), file=stdout)
        else:
            _print_report(report, stdout)
            _print_hosts(env, stdout)
            for line in _silencers(env, report["total"]):
                print(line, file=stdout)
    elif args.command == "audit":
        report = audit_report(env)
        if args.json:
            print(json.dumps(report, ensure_ascii=False), file=stdout)
        else:
            _print_audit(report, stdout)
    elif args.command == "show":
        return _show(_all_skills(env, load_index(env)), args.name, args.source, stdout)
    elif args.command == "search":
        top = args.top if args.top is not None else load_config(env)["top"]
        results = search(_all_skills(env, load_index(env)), " ".join(args.query), top, host=args.host)
        rows = [{k: r[k] for k in ("name", "source", "also", "score", "strong", "path")} for r in results]
        for row, result in zip(rows, results):
            row["name"] = _clean(row["name"], NAME_DISPLAY_CHARS)
            row["source"] = _clean(row["source"])
            row["also"] = list(map(_clean, row["also"]))
            row["path"] = _display_path(row["path"])
            row["description"] = _clean(result["description"], 300)
        if args.json:
            print(json.dumps(rows, ensure_ascii=False), file=stdout)
        elif not rows:
            print("no match", file=stdout)
        else:
            for rank, row in enumerate(rows, 1):
                print("{rank}. {name}  [{source}]  score {score:.4f}\n   {description}\n   {path}".format(
                    rank=rank, **row), file=stdout)
                if row["also"]:
                    print("   also in: " + ", ".join(row["also"]), file=stdout)
    return 0


if __name__ == "__main__":
    sys.exit(main())
