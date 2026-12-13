---
name: thread-handoff
description: "Keep every coding conversation resumable across machines and across agents (Claude Code, Codex, and Antigravity) through append-only thread records: shared Dropbox stores for work projects, repo-local .threads directories for personal iCloud projects. Use when starting any non-trivial task, when the user says resume / continue / pick up / park / done or names a thread, and at the end of every turn to publish a log entry. Also use when the Stop hook reports that no thread entry was published this turn, or when the hook reports a STORE PROBLEM."
metadata:
  version: "2.4.0"
  author: "Ruidong Chen"
  license: "MIT"
  inspired_by: "Multi-session agent handoff (.threads / HANDOFF.md) workflows; append-only multi-agent store and cooperative code_sync Git leases are original."
---

# Thread handoff (v2: append-only store)

A **thread** is one line of work. It lives in the project's shared store:

```
<Dropbox>/projects/<project>/threads/<thread-id>/
├── thread.json                                     written once when the thread is created
├── entries/20261002T140322Z-macmini-claude-code-log.md    one file per published entry, never rewritten
├── entries/…-plan.md / …-status.md / …-handoff.md
└── plan.legacy.md, progress.legacy.md              frozen v1 history (converted threads only)
```

In a repo clone the store is reached through `.threads`, a link (macOS) or junction (Windows) at the
**main worktree root**. Worktrees use the main worktree's link. Each machine has an explicit host tag in
`~/.config/thread-handoff/host` (or `HOST_TAG`); every file it writes carries that tag.

**Where a thread goes** (first match wins; `thread.py where` shows which): personal iCloud repo/folder
(see the exception below) → `THREAD_PROJECT` → the clone's
`.threads` link → the nearest one-line `.threads-project` marker above the folder → a folder under
`<Dropbox>/projects/<p>/…` belongs to `<p>` (data folders, a clone's symlinked `output/`) → the host's
`default-project` (HPC) → the catch-all project `scratch` (Codex task folders, app scratch workspaces, `~`).
There is always an answer, so never stall on where to write. For shared work belonging to a real project, first run
`thread.py bind <project>` (plain folder: writes the marker) or `thread.py link <project>` (clone).

**New shared work repo setup:** If the repo's confirmed Dropbox project already exists but its
`projects/<project>/threads/` directory is missing, you may create that empty directory without
asking again, subject to filesystem permissions. First verify the configured Dropbox root is available
and the existing project folder is the right one. Then run `thread.py link <project>` in the clone.
If an existing clone link is dangling or the project folder is missing, do not guess or create a
replacement store. The personal iCloud rule below still applies.

**Never create, edit, rename or delete thread records by hand.** The permission above covers the empty
project directory only. All per-thread directories, metadata, and entries go through the helper:

Helper: `~/.agents/skills/thread-handoff/scripts/thread.py` (same path on every machine). `thread.py where`
prints the resolved store, project and host.

**Hosts without Dropbox (HPC).** The store root is a synced mirror with the same layout,
`~/threads/projects/<project>/threads/`, named in `~/.config/thread-handoff/store-root` (or
`THREAD_STORE_ROOT`). Work outside a linked clone falls back to the project in
`~/.config/thread-handoff/default-project` (`hpc`). A Mac coordinator runs `scripts/remote_sync.py sync`
every 15 minutes: it copies everything new down, and copies up only files written by HPC (entries named
`…-hpc-…`, threads created on HPC). Expect that delay in both directions. Use the same `thread.py`
commands as everywhere else.

## Personal iCloud projects

Personal projects in iCloud Drive use a real `<repo>/.threads/` directory at the main worktree root.
This includes `~/Library/Mobile Documents/com~apple~CloudDocs` and Desktop/Documents when macOS
identifies those folders as iCloud-managed. Worktrees share their main repo's local store. This policy
wins over `THREAD_PROJECT`, `.threads-project`, configured work defaults, and the Dropbox scratch
fallback; never bind or link a personal project to Dropbox. Outside Git, threads stay in the current
personal folder, or its nearest existing personal `.threads` ancestor.

`thread.py new` initializes the local directory and its `.local-only` marker, which excludes personal
records from the work daily log. Reads and hooks do not create a store. Existing v1 `plan.md` and
`progress.md` remain frozen and readable; publish new v2 entries beside them. A pre-existing `.threads`
link in an iCloud repo is a STORE PROBLEM: preserve its records and repair it before writing.

Git stays local for these projects. Inspect the intended branch and availability, then use the same
`code_sync.py work-start` (without `--update`) and `checkpoint` commands. The helper preserves ownership,
branch and Git-operation checks, commits only exact named files, and records a verified local SHA;
it does not fetch, pull, push or register personal repos with the work fetch service. An exclusively
owned personal checkout may checkpoint its existing branch; concurrent tasks still use separate
branches/worktrees. Do not add a remote for cross-machine handoff. Record local branch/SHA/path and
remaining files, and release the lease when idle. Keep `.threads/` ignored by Git.

## The rule that always applies

**Every turn in a directory with a thread store ends with `thread.py log <id>`.** That includes quick
answers; one bullet is enough. The Stop hook blocks once if no entry from this machine was published
during the turn: publish it and finish, without arguing or working around it.

If the hook or a command reports a **STORE PROBLEM**, stop writing records and tell the user. Examples:
a dangling link (the Dropbox volume is unmounted or not synced), an unapproved real `.threads` directory
outside personal iCloud projects or an explicit `.local-only` store, or a missing host tag. Never write them anywhere else.

## Choosing the thread

1. The user names a thread or pastes an id or path: **RESUME** it.
2. The user gives a task without naming a thread: run `thread.py list`. If an active thread clearly
   matches, say so in one sentence and resume it; otherwise **START**.
3. The hook names the catch-all `scratch`: if the task clearly belongs to one of the projects it lists, `bind`
   (or `link`, in a clone) and START there; otherwise START in `scratch`. Ask the user only if two projects fit.
   In `scratch` the Stop gate starts enforcing once this session has a thread there; a trivial question needs none.

One thread per conversation. If the user changes subject completely, park this thread and start another.

## START

```bash
python3 ~/.agents/skills/thread-handoff/scripts/thread.py new "Short title"
```

This prints the id (`<date>-<host>-<slug>`). Then publish the real plan as a full snapshot:

```bash
python3 ~/.agents/skills/thread-handoff/scripts/thread.py plan <id> <<'EOF'
# Short title
| | |
|---|---|
| Status | active |
## Goal
…  ## Context  …  ## Approach  …  ## Steps  - [ ] 1. …  ## Decisions  - 2026-10-02 · … · why
EOF
```

For multi-file changes, briefly state the plan and continue within the user's authorized scope.
Ask before crossing a permission boundary or changing the requested outcome.
Continue independent work while waiting. Record material decisions in the next plan snapshot.

## RESUME

1. Run `thread.py show <id> --log 5`. It prints the Current state, the latest plan, and the last log
   entries, merged from all machines in time order.
2. Check that this machine matches the **Repo state** line: run `git status --short` and
   `git rev-parse --short HEAD`.
3. Give the user a ≤5-line summary (goal, where things stand, next action, blockers), then continue with
   the Next action unless they redirect. Your first log entry says `Resumed on <machine> via <agent>.`

## Checked code sync (local clones, both agents)

For shared work projects, code and thread records travel separately: pushed Git commits carry code; Dropbox carries immutable
thread entries. Before coding after START/RESUME, establish the intended branch from user/thread
facts, run `code_sync.py inspect --repo <checkout>`, assess other agents/services/jobs, then:

```bash
python3 ~/.agents/skills/thread-handoff/scripts/code_sync.py work-start \
  --repo <checkout> --branch <intended> --owner <session-id> --available --update
```

The prompt hook supplies the session owner. Without one, use a unique host-agent-thread identifier.
A clean tree alone is not availability. Wrong branch, occupied checkout, divergent history, Git operation
or failed fetch refuses. Dirty/ahead changes are preserved. Leases are durable and never expire; use
separate task branches/worktrees for concurrency and do not pull a task's checkout mid-work. Start
registers the repository for the local ten-minute fetch service; fetching never updates working files.

At handoff/park/done, review task-owned changes and validation, checkpoint exact files on `task/<name>`
with `code_sync.py checkpoint --repo <checkout> --branch task/<name> --owner <owner> --message <message>
-- <file> ...`, then record its verified live remote SHA. With no files it pushes existing reviewed task
commits. The accepted workflow authorizes task checkpoint commits/pushes, subject to narrower user
scope; no unrelated files/commits, shared branch, force push, merge or deployment. Add `--release` only
when clean and idle; otherwise log remaining local files and use `release --owner <owner>` once idle.
Failed push means local-only code, never a portable handoff. Full SOP: shared kit
`docs/thread-handoff/SOP.md`. The local helper refuses HPC cluster; preserve cluster-jobs live guards and
its existing guarded remote update mechanism.

## EVERY TURN (before your final message)

```bash
python3 ~/.agents/skills/thread-handoff/scripts/thread.py log <id> <<'EOF'
- What was done, decided, learned or failed (exact paths, commands, error text), and what is next.
## Current state
- Working on: …
- Next action: …
- Blockers: …
- Repo state: `branch` @ `sha` · uncommitted: …
EOF
```

- The helper adds the `### date time TZ · agent · machine · branch@sha` stamp that the daily log reads.
- Use 1–6 bullets, Markdown list items only.
- Include `## Current state` whenever it changed. It **is** the cold-start handoff, and the newest one wins.
- When the plan moved (a Step ticked, a Decision made, the Approach rewritten), publish a new full
  snapshot with `thread.py plan <id>`. Copy the previous plan from `show` and keep earlier Decisions lines.

## PARK / DONE

- **PARK:** complete the applicable checkpoint (local for personal iCloud, pushed for shared work), then publish a log entry whose Current state is a complete cold-start briefing. List
  uncommitted files explicitly; they do **not** travel between machines, because clones are outside
  Dropbox. Then run `thread.py status <id> parked`, and tell the user the resume command.
- **DONE:** publish a final log entry with the outcome, then run `thread.py status <id> done`.

## Waiting for another agent

`thread.py log <id> --kind handoff` publishes a handoff entry. The waiting side runs
`thread.py wait-handoff <id> --after <UTC> --timeout <s>`. It polls for a handoff entry newer than
`<UTC>` and fails explicitly on timeout; never use bare sleeps.

## Writing rules

- Facts over story: paths, commands, versions, error messages, numbers.
- Record what is *not* in the code: why, what was tried and abandoned, what the user said.
- Address Open questions to the user directly, as questions they can answer in one line.
- Do not paste large diffs or file contents into entries; reference paths instead.

---

Authored by Ruidong Chen (MIT License). Inspired by multi-session agent handoff workflows, with an original append-only multi-agent store and cooperative `code_sync.py` Git lease protocol.
