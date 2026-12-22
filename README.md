<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/hero-dark.png">
    <img src="assets/hero-light.png" alt="Skill Selector: a long list of skills with one selected. Works in Claude Code, Codex and Antigravity." width="100%">
  </picture>
</p>

# Skill Selector

Find the right skill when you have hundreds installed.

Agent hosts put every installed skill's name and description into the model's context. Past a few hundred skills that list gets cut: Claude Code drops descriptions once the listing budget is full, and Codex can drop descriptions entirely and leave skills out of the list. The model then picks skills from names alone, or never sees the right one.

Skill Selector keeps your skills where they are and adds one entry point that searches all of them:

- it indexes every `SKILL.md` it can find (Claude Code user and plugin skills, Codex user and plugin skills, Antigravity and Gemini CLI skill folders, `~/.agents/skills`, the Claude app sandbox), across hosts;
- on each prompt, a hook suggests up to three skills when the prompt clearly matches one;
- for prompts in other languages, a skill is suggested only when the prompt names it, and once per session the model is told to search with English keywords first;
- the model loads only the skill it picked.

It is one Python file using only the standard library. It makes no network calls and changes nothing outside `~/.skill-selector/` unless you run `park`, `unpark` or `pack`.

## Install

**Claude Code**

```
/plugin marketplace add <repo>
/plugin install skill-selector@skill-selector
```

Start a new session afterwards; hooks load at session start.

**Codex**

```
codex plugin marketplace add <repo>
codex plugin add skill-selector@skill-selector
```

Codex runs plugin hooks only after you trust them. The next time you open Codex it shows **Hooks need review**: choose **Review hooks** and trust the two `skill-selector` hooks (session start and prompt submit). Until then the skill still works when you call it (`$skill-selector`), but nothing is suggested automatically. Codex asks for this review again after each plugin update.

`<repo>` is `buyuksahinbatu/skill-selector` (or the path of a local clone).

**Antigravity**

```
git clone https://github.com/buyuksahinbatu/skill-selector
agy plugin install <path of the clone>
```

`agy plugin install` copies the folder into `~/.gemini/config/plugins/skill-selector`; hooks run from that copy, so run the command again after you update the clone.

**Claude app** (claude.ai and Claude Desktop)

Run `python3 tools/build_release.py`, then upload `dist/skill-selector.plugin` under Customize > Plugins, or `dist/skill-selector.zip` under Customize > Skills. Hooks do not run in Claude app chat (they do in Cowork), so in chat the model uses the skill when its description fits or when you ask for it. See [Claude app library](#claude-app-library) to bundle the skills you use there.

**Requirements:** `python3` 3.8 or newer on `PATH`. Tested on macOS and Linux. On Windows the hooks need a `python3` command, and `park` is not supported.

## How it behaves

- **Session start:** rebuilds the index (time-boxed to 3 seconds) and, when at least 50 skills are installed, tells the model how to search them when a task needs specialized know-how. It does not ask for a search before every task. The rebuild reuses skills whose `SKILL.md` is unchanged (same path, modification time and size), so unchanged skills are not parsed again. Skills of the current project are not part of this index; they are read separately, for up to half a second more.
- **Each prompt:** the hook sorts the prompt into one of three classes. English (it is confident): suggests up to three skills on a strong match, using rare terms or a full skill name. Not English: suggests a skill only when its full name appears in the prompt; otherwise the search-first reminder rules below apply. Uncertain (short or mixed prompts): suggests a skill only when its full name appears, and never sends a reminder. A prompt with fewer than three words, not counting common words such as "the" or "and", is matched by skill name only, in any language. Text in a script written without word spaces (Chinese, Japanese, Thai and similar) is not treated as short. Generic prompts usually stay quiet.
- **Cleaning:** before matching, the hook removes links (`http://`, `https://`), file paths (a word that starts with `/`, `~/` or `./` and contains another `/`) and paste placeholders such as `[Pasted text #1 +40 lines]`. If nothing is left, it stays silent. Prompts that start with `/`, `$`, `<` or `!` (commands, shell escapes, tag-wrapped agent messages) are ignored; a prompt that opens with a file path is not taken for a command.
- **Search-first reminder:** for a non-English prompt, the hook tells the model the prompt was not matched and to search with English keywords when the task needs know-how its skill list does not cover. Routine work is left to the model. A reminder that is withheld prints nothing.
- **Once per session:** each skill is suggested at most once per session. The search-first reminder is sent at most `reminder_limit` times per session (default 1). After the first prompt of a session, it is sent only for prompts of 8 words or more. A session start with source `clear` or `compact` resets this, because the earlier hints are gone from the model's context.
- **Skills only you may start:** a skill with `disable-model-invocation: true` in its frontmatter is never suggested in a hint. `search` and `show` still find it.
- **Antigravity:** the hook acts only at the start of a user turn, not on every model call within it.
- **Below 50 skills** the host's own list is complete, so the hooks stay silent.

Measured on 1,500 real prompts from the author's own history (mostly Turkish, 3,785 skills installed): about 4% of follow-up prompts got a hint, down from 34% in 0.1.0.

Turn all per-prompt hints off, the reminder included, with `SKILL_SELECTOR_HOOK=off` or with `"hook_suggestions": false` in `~/.skill-selector/config.json`. Turn only the non-English reminder off with `"hook_reminders": false`. Headless or scripted runs can set `SKILL_SELECTOR_HOOK=off` to silence per-prompt hints.

## Commands

The session-start hint prints the full script path. Inside a clone, the script is `skills/skill-selector/scripts/selector.py`.

```sh
python3 scripts/selector.py search 'reconcile supplier invoices' --top 3
python3 scripts/selector.py search 'reconcile supplier invoices' --host codex
python3 scripts/selector.py show <name>
python3 scripts/selector.py doctor
python3 scripts/selector.py index
```

- `search` ranks skills and prints each one's source and `SKILL.md` path. `--json` gives the same as JSON. When copies of a skill differ between hosts, `--host HOST` (`claude`, `codex` or `antigravity`) shows the copy that belongs to that host. Identical installed copies are stored once. An installed skill always comes before a project skill of the same name; the project copy is named under `also in`.
- `show` prints a skill's base directory and full instructions; `--source LABEL` picks among same-name copies. Without it, an installed copy is chosen over the project's.
- `doctor` reports how many skills and how much listing text each source contributes, duplicate names, and files it could not read or skipped, with the reason. It ends with a `Hosts:` section: for Claude Code, Codex and Antigravity, whether the host is present, and whether the skill-selector plugin is installed and enabled there. Below that it lists each switch that silences hints right now (`SKILL_SELECTOR_HOOK=off`, `hook_suggestions` or `hook_reminders` set to false, fewer than 50 skills).
- Commands read the current project's skills for at most 3 seconds; if that is not enough, a note on stderr says that some are missing.
- `index` rebuilds the index after you install or remove skills (it also rebuilds itself after 24 hours). `index --full` reads every skill again instead of reusing unchanged ones.

`~/.skill-selector/config.json` (optional):

```json
{"extra_roots": [], "exclude_sources": [], "hook_suggestions": true, "hook_reminders": true, "hook_candidates": false, "reminder_limit": 1, "top": 3}
```

`extra_roots` adds skill folders. An absolute path is part of the shared index. A relative path is resolved against the working directory on every call and treated like a project folder.

`hook_candidates` turns on a list of up to three candidate names and paths for a moderate match, to confirm with a search. It is off by default and applies to English prompts only.

`reminder_limit` is how many times per session the search-first reminder may be sent. The default is 1; 0 means no limit.

## Audit listing capacity

```sh
python3 skills/skill-selector/scripts/selector.py audit
python3 skills/skill-selector/scripts/selector.py audit --json
```

For each host, `audit` counts skills in its user and plugin sources. Codex's
inventory also includes shared `~/.agents/skills`. The report shows the UTF-8
bytes in skill names and descriptions, plus a count and sample of duplicate
names across those sources. JSON includes all duplicate names and their source
labels. The inventory includes sources excluded from search.

The estimate reserves space for skill names and uses the average description
length to estimate how many descriptions fit. For Claude Code, the default
estimates use 8,000 characters for a 200,000-token context and 40,000 characters
for a 1,000,000-token context. Both use roughly 1% of the context at four characters
per token, with each description capped at 1,536 characters for the estimate.
The default Codex budget is about 8,000 characters. Each host gets a headline
summary. JSON lists each budget assumption and fit count under the host's
`estimates` and both summaries under `headlines`. The host's own warning is
authoritative when it prints one.

Set a single character budget for either host in `~/.skill-selector/config.json`.
A Claude Code override replaces both context-based estimates.

```json
{"listing_budget_chars": {"claude": 16000, "codex": 8000}}
```

## Security and privacy

- **Local only.** No network access, no telemetry, no subprocesses. The selector reads files and prints text.
- **Skill text is untrusted.** Names, descriptions and paths come from third-party `SKILL.md` files and are shown to the model as data. A name that is not a plain identifier (letters, digits, `.`, `_`, `:`, `-`, at most 64 characters) is replaced by the folder name, or the skill is skipped. Control characters, bidirectional, zero-width and other invisible characters, and anything that imitates the selector's own markers are removed from descriptions. In hints, descriptions are cut short and quoted.
- **Folder names in hints.** A hint shows a skill's path only when every folder named by the skill's, plugin's or repository's author is a plain name without spaces (letters, digits, `.`, `_`, `:`, `@`, `+`, `-`). Otherwise it shows a `show <name>` command instead. Your own folders above that, such as `My Projects`, may have any ordinary name. `search`, `show` and `doctor` print paths as they are.
- **Project skills stay in their project.** Skills found through the working directory (`.claude/skills`, `.agents/skills`, `.codex/skills` and relative `extra_roots`) are read on each call and never saved in the shared index, so one repository's skills do not appear in another. Hints mark them `[project]`. A project cannot replace an installed skill of the same name, or provide one called `skill-selector`. The same holds for a name that differs only in letter case or in a prefix such as `plugin:`. With at least 50 installed skills, when one of them also matches a prompt strongly, project skills cannot take every place in the hint. An index built with another `CODEX_HOME` is not used.
- **Links in a project.** A project skill that resolves outside its repository (the nearest folder with `.git`, otherwise the working directory; never your home folder) is skipped. So is a link from any skill, installed ones included, to a file whose name marks it as a secret or that lies in a `.git` folder. `doctor` lists both. A relative `extra_roots` folder outside the repository works, but links may not leave it. If you link a project's skill folder to a shared folder on purpose, add the shared folder to `extra_roots` by absolute path.
- **Disabled plugins.** A plugin set to disabled in `~/.claude/settings.json`, Codex's `config.toml` (`enabled = false` in its `[plugins."name@market"]` table) or Antigravity's `config.json` is not indexed. A Claude Code plugin installed for one project only is still indexed everywhere.
- **Session files.** To keep hints once per session, the hook writes `~/.skill-selector/sessions/<hash>.json`. These files hold skill names, counters and, for project skills, a hash of the path, never prompt text, and are deleted at the first session start after 7 days. If a hook is stopped while it writes a file, the unfinished temporary file is deleted at a later session start: after 7 days in `sessions/`, after a day elsewhere.
- **Shell-safe command.** The search command given to the model quotes the script path with `shlex.quote` and puts the keywords in single quotes, so the shell never expands them.
- **Loading a skill means following it.** Like any installed skill, a skill the model loads can tell it what to do. Install skills only from sources you trust; the selector does not judge skill quality or safety.

## Shrinking the list (optional)

You do not need this to use the selector. If a host struggles with too many skills, you can move some out of its folders reversibly. They stay searchable.

```sh
python3 scripts/selector.py doctor
python3 scripts/selector.py park --source claude-user --keep code-review,debugging
python3 scripts/selector.py park --source claude-user --keep code-review,debugging --apply
python3 scripts/selector.py parked
python3 scripts/selector.py unpark --all
```

- Without `--apply`, `park` only prints what it would move.
- Eligible sources are `claude-user` (`~/.claude/skills`), `codex-user` (`~/.codex/skills`) and `agents-user` (`~/.agents/skills`, which several tools read). Project and plugin skills cannot be parked; disable a plugin in its host instead.
- A symlinked skill is parked by removing the link and recording its target; parking a folder also parks the links that point to it. The target stays where it is, and `search` and `show` still find it there, with source `parked` if no other source holds it.
- Moves use rename only, so a skill is never left half-copied: parking is refused if `~/.skill-selector` is on another disk.
- If `park` or `unpark` is stopped halfway, run either one again: a skill that is in its own folder and has no parked copy counts as not parked. When both copies exist, nothing is changed.
- If an entry in `~/.skill-selector/parked/manifest.json` is damaged, or its folder has moved or become a link, `parked` reports it as `damaged-entry` and exits with 1. The entry is kept and never used; the other skills can still be parked and restored. A manifest that cannot be read at all is refused and left as it is.
- `unpark` refuses to overwrite a path that exists again. Hidden folders such as `.archive` are never indexed or moved. The one exception is Codex's own `.system` folder: its skills are indexed, but never moved.
- The folder that holds parked skills is readable only by you.

## Claude app library

Hooks do not run in Claude app chat. To make a set of skills available there through one upload, bundle them:

```sh
python3 scripts/selector.py pack code-review debugging --out dist
```

Upload `dist/skill-selector-pack.zip` under Customize > Skills, in place of `skill-selector.zip` (both are named `skill-selector`). The uploaded selector searches its bundled library. Use `name@source` for same-name skills. Each skill may include up to 5 MiB of files, counting every linked copy; `--force` lifts that limit. More than 5,000 files and folders in one skill are always refused.

A skill whose own `SKILL.md` holds a private key is refused. Files that look like secrets are left out, and each one is printed: `.env` files, private keys, credential files such as `credentials.json`, `secrets.prod.yaml` or `.npmrc` and their backups, folders such as `.aws` and `.ssh`, and links to any of these. Templates such as `.env.example` are kept. The check goes by file name. By content it finds only private keys, on lines of their own or in a JSON string, in the first 64 KiB of a file, so a password inside an ordinary file is not found. Look through the archive before you upload it.

## Uninstall

- Claude Code: `/plugin uninstall skill-selector@skill-selector`, then `/plugin marketplace remove skill-selector`.
- Codex: `codex plugin remove skill-selector@skill-selector`, then `codex plugin marketplace remove skill-selector`.
- Antigravity: `agy plugin uninstall skill-selector`, or the plugin's page under Customizations.
- Run `unpark --all` first if you parked anything, then delete `~/.skill-selector/`.

## Limits

- Matching is lexical (BM25 over names, descriptions and the start of each skill body). It does not understand synonyms; the model bridges that by choosing the search keywords.
- A skill named in the prompt is suggested only when it is among the three best lexical matches, so a short generic name (for example `blog`) can be outranked by longer sibling skills. Ask for a search by name instead.
- Suggestions are hints. The model decides whether a skill fits, and following a non-English reminder is up to the model too: it worked in most but not all of our test runs.
- Codex has a built-in skill search for its own skills. This plugin adds search across all hosts' skill folders and the prompt-time hints.

## Development

```sh
python3 -m unittest discover -s tests -v
python3 tools/build_release.py --out dist
```

Tests run against a temporary home directory and never touch your real skill folders.

## License

MIT
