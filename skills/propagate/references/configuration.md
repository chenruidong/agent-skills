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
 "schedule": "03:00"}
```

- `kit`: this Mac's hydrated shared kit. `python`: the interpreter the job runs with (default: the one
  running `schedule install`).
- `agents`: absolute paths, found on PATH plus `~/.local/bin`, `/opt/homebrew/bin` and `/usr/local/bin`
  (`antigravity` resolves to the `agy` binary). `null` means that CLI is not on this Mac (skipped, except
  Antigravity Macs with `~/.gemini/config` present perform install-only verification and write a distinct
  `installed-unassessed` receipt rather than `passed`).
- The host tag is read at run time from `~/.config/thread-handoff/host`.
- Re-run `schedule install` after moving the kit or an agent; it is safe to repeat. The LaunchAgent's
  PATH is that list plus the system directories.

## Recipes

If the skill has `tests/`, the default is unittest discovery of `test_*.py`; zero tests fails.
Thread-handoff also has a disposable native workflow probe (`scripts/verify_thread_handoff.py`). It
checks startup fast-forward, a named-file pushed checkpoint, the local remote SHA, a clean checkout,
the released lease, native hook evidence and the thread log. Git writes go only to temporary local
repositories.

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
`{agent}`, `{host}`, `{evidence}` and `{executable}` are replaced. Timeouts are 1-900 seconds per
check, 120 for installation and 240 for the assessment. Checks must assert meaningful behavior and
return nonzero on failure. Fix the source, retest, and publish again, rather than letting each Mac
run a different version.

## Assessment

The packet assessment uses each Mac's existing CLI model selection and login. Codex runs with a
read-only sandbox, shell and delegation disabled, and an empty MCP override. Claude runs with Read
only, prompting actions denied, and no MCP servers. Antigravity (`agy`) runs with `--sandbox`,
`--disable-slash-commands`, a disposable `--settings` file denying `command(*)`, `write_file(*)`,
`mcp(*)`, `read_url(*)`, and `execute_url(*)`, `--output-format stream-json`, `--json-schema`,
`--print-timeout 180s`, and global kit hooks disabled (`THREAD_HANDOFF_DISABLE=1`,
`CLUSTER_JOBS_DISABLE=1`, `FASTITER_DISABLE=1`). Acceptance needs the checks, the installed bytes
and discovery link, zero disallowed tool calls or soft denials, and a structured `passed` verdict.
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
