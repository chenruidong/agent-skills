---
name: propagate
description: Roll out tested shared-kit skills across Macs asynchronously via Dropbox and each host's 03:00 LaunchAgent (no SSH), recording per-agent verification receipts. Use when publishing or retiring a skill, checking rollout status, setting up the nightly schedule, or reviewing last night's propagate run.
metadata:
  version: "2.4.1"
  author: "Ruidong Chen"
  license: "MIT"
---

# propagate: publish here, every Mac verifies it at night

No SSH, no passwords, no remote control. The shared Dropbox kit carries code and records. Each Mac
pulls work for itself, using its own Python, agent logins and hooks. Spell the command out in each
call (no alias or `$VAR`; zsh breaks them):

```bash
python3 ~/.agents/skills/propagate/scripts/propagate.py status
```

## Publishing a tested skill

1. Test the change in the kit on this Mac with one agent (the source pair): the skill's tests plus
   whatever the change needs. Install it here with `kit.py --apply --only NAME --replace NAME`.
2. Publish it:
   ```bash
   python3 ~/.agents/skills/propagate/scripts/propagate.py publish repo-check --source imac/claude --tested "23 unittest OK on 3.8.20 and 3.9.6; live hook smoke test; evidence: thread <id>"
   ```
   `--source` is this Mac's thread-handoff host tag and the agent that tested it. `--tested` records
   what actually passed; never write a planned test as passed. The user's request to propagate a skill
   authorizes the publish. Publishing changes nothing on any Mac by itself.
3. Tell the user that each Mac verifies it at its next 03:00 run, and that `status NAME` shows where it
   stands. Record the request id in the thread.

The request (`<kit>/rollouts/requests/<id>.json`) pins the skill's files plus `kit.py` and `wiring/`
by hash, along with the check recipe and the source attestation. If the skill is edited after
publishing, every Mac waits ("kit files differ") until the edit is tested and published again. Only
the latest request per skill is processed; a new publish supersedes older ones.

## Retiring a skill everywhere

To uninstall a skill from every Mac (all agents), first retire it in the kit: remove it from `SKILLS`
and `ANTIGRAVITY_SKILLS` in `kit.py`, add it to `RETIRED`, and add its hook needle to `RETIRED_HOOKS`
if it installed hooks. Test `kit.py --retire NAME --apply` in a scratch HOME (`HOME=/tmp/x KIT_HOME=/tmp/x`).
Then:

```bash
python3 ~/.agents/skills/propagate/scripts/propagate.py retire NAME --tested "kit.py --retire in a scratch HOME: hooks stripped, other hooks kept; evidence: thread <id>"
```

The retire request pins only `kit.py` and supersedes the skill's install request. At 03:00 every pair,
the publishing Mac included, runs `kit.py --retire NAME --apply` (hooks and Antigravity plugin first,
then the folder and discovery links, all moved to `~/.agents/skills-backup`) and checks that this agent
no longer sees the skill: no folder, no discovery link, no hook naming `skills/NAME/`. The receipt
says `RETIRED` or `FAILED: Still present ...`. A Claude or Codex session that was open during the
removal may keep the old hook list until it is restarted.

## What each Mac does at 03:00

`propagate.py nightly` runs from the Mac's LaunchAgent `com.ruidong.skill-propagate`. It is a plain
script: no prompts, no network beyond what the agent CLIs use. For the latest request of each skill,
and for each agent installed on this Mac (the source pair itself is skipped):

- **waits** while Dropbox has not delivered exactly the pinned bytes or the recipe differs. These
  pairs retry every night and write no receipt;
- otherwise **installs only that skill**: `kit.py --apply --only NAME --replace NAME`, which keeps
  a backup of the previous copy in `~/.agents/skills-backup`;
- checks the installed bytes and the agent's discovery link (skipping skills not enabled for that agent in `kit.py`);
- runs the recipe checks (the skill's `propagation.json`, else its `tests/`);
- runs a fresh assessment, without tools and inside a macOS sandbox, with that Mac's existing Codex or Antigravity (`agy`) login, or a long-lived token for Claude (on an Antigravity Mac without the `agy` CLI installed, writes a distinct `INSTALLED-UNASSESSED` receipt after installing and running non-adapter checks, never faking `PASSED`);
- writes a receipt to `<kit>/rollouts/receipts/<id>/<tag>-<agent>-<attempt>.json` and a heartbeat to
  `<kit>/rollouts/hosts/<tag>.json`. Each file has a single writer, so Dropbox never has to merge.

After the installs it compares every kit skill on this Mac with its published version (never published: with the kit's
source) and reports what differs in the log, the heartbeat and `status`. It only reports: it never installs, overwrites
or publishes anything because of a difference. An installed copy that was edited in place may hold work that exists
nowhere else, so look at both sides before replacing either.

A failed pair is not retried automatically. Fix the source, test it, and publish again, or run
`nightly --retry-failed` on that Mac once the cause is understood (for example, a login that had
expired). An interrupted attempt (killed or crashed run) is treated the same way. A missing agent CLI
is reported as skipped. On failure, the newly installed copy stays in place: the receipt says so, and
the previous copy is in `~/.agents/skills-backup/`. Do not restore it or repair anything on that Mac
unless the user asks.

A Mac that is asleep at 03:00 runs the job when it wakes. A Mac that is off skips that night, and
`status` flags any Mac with no run for 36 h.

## Status and logs

- `status [NAME] [--all]`: per rollout, every Mac/agent pair is listed as `source`, `PASSED`,
  `INSTALLED-UNASSESSED`, `FAILED: reason`, `waiting: reason`, `skipped` or `not yet run`. Below that,
  each Mac's last nightly run. Read it to the user in a few lines.
- `differences [NAME]`: the same comparison for this Mac, now. Changes nothing.
- `last`: the latest nightly block of this Mac's log, `~/Library/Logs/skill-propagate.log`.
- Evidence for each attempt stays on that Mac in `~/.local/state/skill-propagate/jobs/<id>/<attempt>/`.
  It holds the install output, check output, prompt and native agent output. Keep it private.
- `nightly --dry-run` shows what tonight would do and writes nothing. `nightly --only NAME` limits a run to one skill.

## Setting up a Mac (once each, on that Mac)

```bash
python3 "<that Mac's kit>/skills/propagate/scripts/propagate.py" schedule install
```

This finds the kit and the `codex`/`claude`/`agy` executables (pass `--kit`, `--codex PATH`, `--claude PATH`,
`--antigravity PATH` when they are not found). It writes `~/.config/skill-propagate/local.json`, installs the
LaunchAgent at 03:00 (`--hour/--minute` to change it), and registers the Mac in `<kit>/rollouts/hosts/`.
Claude needs a token of its own for these checks, because its usual sign-in expires and cannot be renewed inside the sandbox. The user
makes one with `claude setup-token` and keeps it in a file that only they can read; never ask them to paste it to you. Then add
`--claude-token FILE`: only the file's place is kept, in `local.json`. Without a token, or if others could read it, Claude is not
started and the receipt says `Claude has no sign-in for nightly checks on this Mac`. A token lasts a year; an expired or cancelled one
gives `Claude's sign-in was refused or has expired`.
`schedule status` and `schedule uninstall` do what they say. The job runs the kit's own copy of
`propagate.py`, so an update to propagate reaches each Mac through Dropbox. It needs a thread-handoff host
tag (`~/.config/thread-handoff/host`).

Not covered: Windows (no scheduled task yet), a Mac that is never awake or logged in at night, and
CLI logins or hook trust that lapse on a Mac. Those show as failed or not yet run. New hooks still need
the user's trust review in Codex on each Mac. Never change logins, trust or permissions to make a check
pass.

Details: [configuration and recipes](references/configuration.md).

---

Authored by Ruidong Chen (MIT License).
