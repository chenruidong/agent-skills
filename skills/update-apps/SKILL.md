---
name: update-apps
description: Update this Mac's local web apps from their git remotes. For each app registered in the apps dashboard, fetch; if its checkout is behind origin/main, fast-forward it (only when that is safe); then, if that worked, work out whether the running app needs an update (restart, dependency install, deploy of a copy) and do it, checking the result with the dashboard. Use when the user asks to update, refresh, sync, pull or upgrade their apps or local apps, asks whether any app is behind its remote or running old code, asks what last night's automatic update did, or says "update-apps". It also runs by itself every night at 2:00 (a LaunchAgent). This Mac only; the other Mac runs its own copy.
metadata:
  version: "1.2.0"
  author: "Ruidong Chen"
  license: "MIT"
---

# update-apps: pull what is behind, then update what needs it

The apps are the ones registered in this Mac's apps dashboard (skill `apps-dashboard`; its `scan` gives
each app's checkout, process and LaunchAgent). The fast-forward goes through `code_sync.py` (skill
`thread-handoff`), never a bare `git pull`. Both skills must be installed here.

Spell the command out in each shell call (no alias, no `$VAR`; zsh breaks them):

```bash
python3 ~/.agents/skills/update-apps/scripts/updateapps.py status
```

## The usual run

1. `status` fetches every app's repository once and prints, per app, what will happen and what that
   pull would mean for the running process. Read it to the user in a few lines.
2. `update` does it: pull what is safe, then for each running app decide whether it needs an update, and
   restart those that only need a restart. It prints each step and ends with `done`, `needs you`,
   `FAILED`. Run `update --dry-run` first when the user wants to see the plan before anything moves.
3. Handle each `needs you` line (below), then tell the user what was pulled (old..new), what was
   restarted and is up, and what is left for them. Log the SHAs and restarts in the thread entry.

`update <id> ...` limits it to some apps. `pull <id>`, `needs <id>` and `restart <id>` are the single steps.

## The nightly run

`update` also runs every day at 02:00 from a LaunchAgent, `com.ruidong.update-apps` (a plain script: no
agent, no prompts). It writes to `~/Library/Logs/update-apps.log`; each run is one block, from
`== update-apps <time> (scheduled)` to `== finished <time>, exit N`.

- "What did last night's update do?": `updateapps.py last` prints the latest logged block. Read it to the
  user as you would a run of your own: what was pulled, what was restarted, what needs them.
- `updateapps.py schedule status` shows whether it is loaded, the next run, and its last exit code.
  `schedule install [--hour H --minute M]` (re)installs it and is safe to repeat; `schedule uninstall`
  removes it. Installing does not run an update. To run it now the way 2:00 does:
  `launchctl kickstart gui/$(id -u)/com.ruidong.update-apps`, then `last`.
- It does exactly what `update` does, with `--ignore-hints` never set. It cannot do `deps`, `deploy` or
  `manual-restart` steps; those appear as `needs you` lines, and again each night until someone does them.
  An app whose `deploy` line keeps coming back may already run the new code (a release built before the
  merge); check, then deploy or say so.
- If the Mac is asleep at 02:00 launchd runs it on wake; if it is off, that night is skipped. Another
  Mac needs its own `schedule install`.
- A failed night shows as `FAILED:` lines and exit 1 in the log; nothing else notifies. When the user
  asks you to update apps, look at `last` first: it tells you what is already done and what is waiting.
- An attempted fetch that fails also makes `update` (including `--dry-run`) return exit 1 and name
  the affected apps under `FAILED:`. Expected skips such as a folder with no remote remain non-failures.

## What gets pulled

A checkout is fast-forwarded only when all of these hold; otherwise it is left exactly as it is, with
the reason on its line:

- it is a git checkout with an `origin` remote, on its default branch (`origin/HEAD`, else main/master),
  tracking `origin/<that branch>`; a task branch is never switched;
- it is behind and **not ahead** (diverged is skipped), with **no uncommitted files**;
- no other task owns it (a code_sync lease) and no process other than the app itself, this agent session
  and its children has its working directory in it. A shell or an editor sitting there counts as "in use".
  Say which process it is and let the user decide; `--ignore-hints` pulls anyway, only on their word;
- the app did not (re)start in the last 10 minutes (`UPDATE_APPS_RECENT_MINUTES`). A fresh restart or release
  folder usually means another session is mid-deploy, which cwd hints cannot show and a clean tree does not
  rule out. Say so and try again later; `--ignore-hints` overrides this too, only on the user's word;
- it is not an iCloud/personal repository (code_sync keeps those local by design: no fetch, no pull).

It fetches with code_sync's own flags (no prune, no tags, no prompts). The pull is `work-start --update`,
then `release`, so the lease is given back. Pulling registers the repo with code_sync's background fetch
(every 10 minutes); that is expected. Apps with no git checkout, no origin, or served from another
machine are reported and skipped.

## Does the app need an update?

The question is asked of the running process, whether or not this run pulled: the commit the checkout was
on when the process started (the reflog) against what is checked out now. So an app that an earlier pull
left on old code is found too. Files that changed since the process started decide:

| Verdict | Meaning | What to do |
|---|---|---|
| `current` / `not-running` / `none` | nothing to do (running the checked-out code / not running, it loads the new code when it starts / only docs and tests changed) | nothing; never start an app that is not running |
| `restart` | code changed, the process runs from this checkout, its LaunchAgent is loaded | `update` kickstarts the LaunchAgent and runs `appsd check <id> --wait 20`; the dashboard goes last |
| `deps` | as `restart`, plus a dependency manifest changed (pyproject, requirements, package.json, lockfiles, environment.yml) | install per the repo's docs, then `restart <id>` |
| `deploy` | the process runs a copy elsewhere (a release folder, a built site), not the checkout | the app's own deploy/build step; the copy changes through nothing else |
| `manual-restart` | code changed but no loaded LaunchAgent starts it (started by hand, or on demand) | tell the user; do not start or stop it from here |
| `hold` | new code, but the checkout has uncommitted files, or a watched checkout (below) has uncommitted edits made since the process started: a restart would run them | leave it; tell the user |
| `wait` | a restart is due, but the app (re)started in the last 10 minutes: someone may be deploying it | do not restart; tell the user, re-run `status` later |

### Code from other checkouts

An app whose process also imports code from other checkouts (a sibling repository installed editable, say)
declares them in its own checkout's `.update-apps.json`:

```json
{"also_runs": [{"repo": "../analysis_imitation", "paths": ["imitation_phys/*.py"]},
               {"repo": ["../imitation_master", "../mworks/imitation"], "paths": ["imitation_utils/*.py"]}]}
```

`repo` is relative to the app's checkout (or absolute, or `~/…`); a list means the first that is a checkout on
this Mac. `paths` are fnmatch patterns relative to it (`*` also crosses `/`). Files there that changed since the
process started count towards its verdict as `<checkout>/<path>`: committed changes from the commit that
checkout was on then (its reflog), uncommitted ones only if edited after the start (`hold`, not `restart`).
They are never classed as docs or dependencies, so other work in that repository (tests, a manifest, another
package) does not trigger anything. Those checkouts are not fetched or pulled here; one that is another app's
checkout is pulled as that app's. A missing checkout or a bad file is a `note:` line, never a failure.
`electrogui` uses this: its server refuses to load results once watched code changes after startup.

For `deps`, `deploy` and `manual-restart` the output lists lines from the repo's own `AGENTS.md`,
`CLAUDE.md` and `README.md` that mention updating, deploying or restarting. Read those files and run exactly
what they document, then `restart <id>` (or the documented restart) and
`python3 ~/.agents/skills/apps-dashboard/scripts/appsd.py check <id> --wait 20`. When nothing documents the
step, or it is unclear, stop and ask; do not invent a build or install command, and do not run an
installer from a repo the user has not asked you to update. Look at the dependency diff
(`git -C <repo> diff <old>..HEAD -- <file>`) before deciding that a manifest change is more than a version bump.

## Checking and failures

- `restart` ends with the dashboard's `check`. A `✗` line means the app is not healthy: read the log paths
  it prints, fix or report; do not loop restarts. If the dashboard itself fails to come back, read
  `~/Library/Logs/apps-dashboard.log` and give the user the exact `launchctl` command to run.
- `fetch failed` is usually ssh (`BatchMode`, no prompt) or the network (git.example.org needs the campus
  network or VPN). Report it; do not fall back to another remote or a bare `git pull`.
- `code_sync refused` means the checkout changed between the survey and the pull; re-run `status`.
- Exit codes: 0 ok, 1 a step failed, 2 usage, 3 the dashboard is not installed on this Mac.

## Rules

- This Mac only. The other Mac has its own checkouts and LaunchAgents: tell the user to run the skill
  there (no password ssh from an agent; see the `apps-dashboard` skill).
- Never switch, stash, reset, clean or merge a checkout by hand, and never `git pull`. If a skipped app
  should be updated, tell the user why it was skipped and what they would have to do.
- Restart only through the app's LaunchAgent. Do not start, stop or reconfigure anything else, and do not
  touch the `tailscale serve` setup.
- Unregistered listeners are not updated; to bring one in, `appsd register` it first.

## Tests

```bash
cd ~/.agents/skills/update-apps && python3 -m unittest discover -s tests
```

About a minute: scratch git repositories and the real code_sync with a scratch config; nothing real is touched.

---

Authored by Ruidong Chen (MIT License).
