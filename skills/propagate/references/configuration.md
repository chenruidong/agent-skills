# Configuration and verification recipes

The shared Dropbox kit carries code and rollout records. Each Mac uses its own Python, agent
executables, agent login, trusted hooks and installed skills. Nothing connects one Mac to another;
no credentials move.

## The rollout store

`<kit>/rollouts/` (outside skill discovery; kit.py ignores it):

| Path | Writer | Content |
|---|---|---|
| `requests/<id>.json` | the publishing Mac, once | schema 2: skill, source pair, tested text, pinned package (file hashes of the skill, `kit.py`, `wiring/`), recipe |
| `receipts/<id>/<tag>-<agent>-<attempt>.json` | that Mac | passed/failed, error, assessment summary, verifier version, local evidence path |
| `hosts/<tag>.json` | that Mac | registration (schedule, agents, kit, python) and the last nightly run's outcome per pair |

Files whose name differs from their id (Dropbox conflicted copies) and unreadable files are ignored.

## Each Mac's configuration

`schedule install` writes `~/.config/skill-propagate/local.json`:

```json
{"schema": 1, "kit": "/Users/alice/Dropbox/agent-skills",
 "python": "/Users/alice/miniconda/bin/python3",
 "agents": {"codex": "/Users/alice/.local/bin/codex", "claude": "/Users/alice/.local/bin/claude", "antigravity": "/Users/alice/.local/bin/agy"},
 "claude_token_file": "/Users/alice/.config/example/claude-token",
 "schedule": "03:00"}
```

- `kit`: this Mac's hydrated shared kit. `python`: the interpreter the job runs with (default: the one
  running `schedule install`).
- `agents`: absolute paths, found on PATH plus `~/.local/bin`, `/opt/homebrew/bin` and `/usr/local/bin`
  (`antigravity` resolves to the `agy` binary). `null` means that CLI is not on this Mac (skipped, except
  Antigravity Macs with `~/.gemini/config` present perform install-only verification and write a distinct
  `installed-unassessed` receipt rather than `passed`).
- `claude_token_file`: where this Mac keeps a token from `claude setup-token`, set with `--claude-token FILE`. The file must be a plain
  file, not a link, owned by this user and closed to everybody else, also by access rules (ACLs). Nobody else may be able to change it, the
  folders on the way, or `local.json`. The token itself is never in the settings, a receipt, a log or a command line. A later
  `schedule install` without the option keeps the place.
- The host tag is read at run time from `~/.config/thread-handoff/host`.
- Re-run `schedule install` after moving the kit or an agent; it is safe to repeat. The LaunchAgent's
  PATH is that list plus the system directories.

## Recipes

If the skill has `tests/`, the default is unittest discovery of `test_*.py`; zero tests fails.
Thread-handoff also has a disposable native workflow probe (`scripts/verify_thread_handoff.py`). It
checks startup fast-forward, a named-file pushed checkpoint, the local remote SHA, a clean checkout,
the released lease, native hook evidence and the thread log. Git writes go only to temporary local
repositories. It starts an agent with the person's own hooks and with commands, which no lock can hold without taking away what it tests.
So the nightly job does not run it, and its receipt says so (`not_run`). Run it yourself, with `--attended`, before publishing.

For other checks, put a reviewed `propagation.json` in the selected skill:

```json
{
  "checks": [
    {"kind": "unittest", "path": "tests", "timeout": 180},
    {"kind": "script", "path": "scripts/verify_fixture.py",
     "args": ["--agent", "{agent}", "--evidence", "{evidence}"], "timeout": 300}
  ],
  "instructions": "Require expected fixture outputs and review this agent's invocation syntax."
}
```

Only Python scripts under that skill may be selected. Paths are relative POSIX paths and cannot
escape through `..` or nested symlinks. Scripts are reviewed, version-pinned trusted code and run
with normal host permissions, not in an OS sandbox. Args are passed without a shell; the exact tokens
`{agent}`, `{host}` and `{evidence}` are replaced. A check may not start an agent (`{executable}` is refused). Timeouts are 1-900 seconds per
check, 120 for installation and 240 for the assessment. Checks must assert meaningful behavior and
return nonzero on failure. Fix the source, retest, and publish again, rather than letting each Mac
run a different version.

## Assessment

Codex and Antigravity run with their existing login, Claude with the token from `claude_token_file`, each with its own default model, through `scripts/locked_agent.py` (macOS only; elsewhere the
assessment fails). It gets no tools and an empty temporary home, so none of the person's settings, hooks, plugins or servers. Everything it
starts is inside a macOS sandbox where no other program can start and that can read only system files, the program and its login, write only that temporary folder (for Codex also its
own login, which renews itself) and reach only the agent's own service. Claude gets its token as `CLAUDE_CODE_OAUTH_TOKEN` and an empty
settings folder. The token's file, `.credentials.json`, `~/.claude.json` and the keychain stay closed to it, and it never falls back to them. The lock is tried before every question. If it does not hold, or
somebody else on the Mac could change the agent's program, nothing is asked and the receipt says `failed`. Acceptance needs the checks,
the installed bytes and discovery link, no tool use, and a complete `passed` verdict.
A bare exit 0 is not enough.

Interfaces were checked against installed help and the official
[Codex non-interactive documentation](https://learn.chatgpt.com/docs/non-interactive-mode) and
[Claude Code headless documentation](https://code.claude.com/docs/en/headless).

## Recovery

- `waiting`: nothing to do. Dropbox will deliver, or publish again after testing an edit.
- `FAILED`: read the receipt and the local evidence on that Mac. Fix the source and publish again, or,
  for a cause outside the skill such as an expired login, run `nightly --retry-failed` there.
- Interrupted attempt (a `started.json` without `receipt.json`): look at the attempt folder and at
  `worker.lock/owner.json` / `nightly.lock/owner.json` under `~/.local/state/skill-propagate`. If the
  owning PID is gone, the user may authorize removing only that stale lock, then
  `nightly --retry-failed`. Never auto-expire a lock.

Version 1.x dispatched jobs over interactive SSH from a four-host `hosts.json`. That path and its
batch commands (`start`, `run`, `receive`) were removed in 2.0.0. Old batch folders under
`~/.local/state/skill-propagate/batches/` are history only. The 1.1.0 code is in the kit's `attic/`.
