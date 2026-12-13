---
name: daily-log
description: Build or consult the user's daily work log — one HTML page per day in the Dropbox folder agent-daily-log/, aggregated from every repo's .threads/*/progress.md and summarized in prose. Use when the user asks what they (or the agents) did today / yesterday / on a date, asks for the daily log or summary to be (re)generated, wants a repo added to the daily log, or asks why a day's page is empty or missing its narrative.
metadata:
  version: "1.1.0"
  author: "Ruidong Chen"
  license: "MIT"
---

# Daily log

The thread-handoff agents leave stamped entries (`### 2026-09-06 14:22 EDT · codex · mbp · …`) in each
thread's `progress.md`. `daily_log.py` gathers those across the repos listed in a shared config and renders
one page per day, with an LLM-written narrative on top. Everything lives in one Dropbox folder so every
machine sees the same pages:

Canonical entry bodies are Markdown `-` list items. The collector also normalizes legacy Claude Code
entries written as free-form paragraphs, tables, or fenced blocks below a stamp, so Claude Code and Codex
produce the same daily-log representation without rewriting source `progress.md` files.

```
<Dropbox>/agent-daily-log/
├── config.json              repos to include, narrator (claude|codex|none), narrate_hour, orchestrator_machine
├── index.html               all days, newest first
├── latest.html              redirects to today
├── 2026-09-06.html          the day page: summary line · narrative · repo/thread cards · timeline
└── narratives/2026-09-06.md the narrative (frontmatter records hash/runs/narrator; body is Markdown)
```

Script: `python3 ~/.agents/skills/daily-log/scripts/daily_log.py <command>`

| Command | Use it when |
|---|---|
| `json [--date YYYY-MM-DD]` | You need the day's facts to answer "what did I do…" — read this, then answer in chat |
| `render [--date D] [--all]` | Pages look stale; rebuild today+yesterday (or every day with `--all`) |
| `narrate [--date D] [--force]` | The user wants the prose summary now (it otherwise runs after `narrate_hour`) |
| `add-repo [path]` | A repo has threads but never shows up in the log |
| `config` | Something is off: shows folder, Dropbox roots, resolved repos, orchestrator machine |
| `install-schedule` | User wants automation on this machine (hourly launchd job; only one machine should run it) |

## Answering "what did I work on …"

1. Run `daily_log.py json --date <date>` (default today). If `repos` is empty, say so — nothing was logged.
2. Answer from the data in a few sentences: per repo, what moved and where it stands (`current.next action`,
   `current.blockers`), who did it (`agent`, `machine`) only when that matters. Quote paths and commit ids.
3. Mention the page path (`agent-daily-log/<date>.html`) once if the user may want the full view.
Do not re-derive this from raw `progress.md` files when the JSON is available; the script already resolves
repos, dates and stamps consistently.

## Writing the narrative yourself

When the user asks for today's summary and the configured narrator is unavailable (no `claude`/`codex` on
PATH, or `narrate` reports the narrator failed), write it yourself from the `json` output using the same
shape: one paragraph (3–6 sentences), then `**Open loops**` bullets (≤6), then `**Decisions**` bullets if
any. Save it as `narratives/<date>.md` with this frontmatter, then run `render --date <date>`:

```
---
date: 2026-09-06
hash: manual
runs: 1
narrator: <your agent name>
machine: <hostname>
generated: 2026-09-06 21:40 EDT
---
```

`hash: manual` means `tick` will replace it with the configured narrator's version later that evening if
entries change; use `narrate --force` afterwards if the user prefers to keep the automated one.

## Rules

- New thread records live at the main Git worktree root. `add-repo` resolves that root even
  when called in an external Codex worktree. Collection also scans registered Git worktrees
  and legacy `.claude/worktrees/*/.threads` folders; main-root records win duplicate slugs.
  Worktree-specific local-only markers remain excluded.

- `.threads/.local-only` in a repository or an ancestor is an explicit opt-out. Do not register,
  collect, copy, or summarize that repository in this shared log; preserve its local thread updates.
  The collector and `add-repo` enforce this marker. Only an explicit user request can remove it.
- Never edit `progress.md` files to "fix" the log; the log is a view. Fix the view or ask the thread's agent.
- `config.json` is shared by every machine via Dropbox. Repo entries are relative to the Dropbox root
  (`projects/sync-tool`) so they resolve everywhere; `add-repo` writes them that way.
- Only the machine named in `orchestrator_machine` runs the hourly `tick`; on other machines `tick` exits
  silently. Manual `render`/`narrate` work anywhere.
- If Dropbox cannot be detected (`~/.dropbox/info.json` missing), the script needs `DAILY_LOG_DIR` set —
  tell the user rather than guessing a folder.

---

Authored by Ruidong Chen (MIT License).
