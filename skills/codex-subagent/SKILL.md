---
name: codex-subagent
description: "Orchestrate headless OpenAI Codex CLI subagents defaulting to GPT-6.3-Astra (`gpt-6.3-astra`). Use when the user asks to delegate work to Codex/Astra, run Astra 6.3 threads, hillclimb on a benchmark/URL/repo with parallel Astra + moonshot threads, steer Codex threads mid-run, or run automated interval check-ins while Astra iterates."
metadata:
  version: "1.1.0"
  author: "Ruidong Chen"
  license: "MIT"
  inspired_by: "OpenAI Codex CLI headless subagent orchestration and eval-locked autonomous hillclimbing (autoresearch-style) loops."
---

# Codex Subagent Orchestration (GPT-6.3-Astra)

Use OpenAI Codex (`gpt-6.3-astra` by default) as headless worker threads while **you** (the orchestrator, e.g., Gemini 4 Neon) own problem framing, eval integrity, coherence, verification, steering, and user communication.

Why this split works: `gpt-6.3-astra` is exceptionally strong at deep technical iteration and making a clearly measured metric go up, but its raw output can be terse, dense, or drift off-track if left unguided. The user talks to you; you verify the eval, spin up and steer Astra threads, verify their diffs and scores independently, and report back in plain English.

Runner script (self-contained, Python 3 stdlib):
```bash
python3 ~/.agents/skills/codex-subagent/scripts/codex_astra.py <subcommand>
```

State and logs for every thread live under `~/.codex-astra/threads/<label>/` (`meta.json`, `turn-NN.prompt.md`, `turn-NN.md`, `turn-NN.events.jsonl`, `turn-NN.stderr`).

## Requirements
- `codex` CLI on `PATH` (tested with `codex-cli 0.177.1`; `gpt-6.3-astra` requires a current CLI — run `codex update` if an older CLI rejects `gpt-6.3-astra`) and signed in (`codex login status`).
- Never modify `~/.local/bin/codex-dry` or `~/.local/bin/codex-budget` (those belong to Claude Code's `codex-while-quota-lasts` skill).

## 1. Check live budget first (zero quota cost)

Always run before the first delegation in a session, before scaling up parallel threads, and during periodic check-ins:

```bash
python3 ~/.agents/skills/codex-subagent/scripts/codex_astra.py budget
```

It queries the local `codex app-server` (`account/rateLimits/read`) without spending quota and prints a tier line plus JSON:
`CODEX GREEN | weekly 12% (resets Sat 23:49) | pace +8`

| Tier | Policy |
|---|---|
| **GREEN** | Default to `gpt-6.3-astra` (`--effort high`, or `xhigh`/`max` for hard bottlenecks). Run parallel threads (typically 2–4, up to what the user requests) as long as every writable thread has its own isolated worktree/directory. |
| **GREEN + surplus note** | Weekly resets within 24h with 30%+ unused: delegate generously (extra moonshot or verification threads). |
| **AMBER** | 5h ≥ 70%, weekly ≥ 85%, pace > +25, or spend left ≤ 25%: scale down to 1–2 threads and drop effort to `--effort medium` or `--effort low` unless the step is hard. |
| **RED** | 5h ≥ 90%, weekly ≥ 95%, limit reached, or spend left ≤ 10%: start no new Codex threads. Report the reset time to the user and either continue yourself or wait. |
| **UNKNOWN** | Limits unreadable: check `codex login status`, report the note once, and ask before proceeding. |

**Effort note:** `gpt-6.3-astra` supports `low`, `medium`, `high`, `xhigh`, `max`, `ultra`, and `persistent`. Default is `high`. Avoid `ultra` and `persistent` unless intentionally wanted (`ultra` enables Codex's own automatic internal task delegation and can multiply quota burn unpredictably; `persistent` enables long-running multi-hour persistence).

## 2. Mode A — Hillclimbing Orchestration ("Neon orchestrates Astra 6.3")

Use this mode whenever the user asks to hillclimb on a URL, benchmark, competition, optimization problem, or measurable target with Astra 6.3 threads.

### Phase 1: Audit the eval BEFORE spawning any Astra thread (blocking gate)
Astra is a "make big number go up" engine — any flaw, leakage, or mismatch in the eval will be exploited or wasted on noise. Before spinning up a single Astra thread:
1. Inspect the target URL, repo, problem spec, and evaluation script yourself.
2. Verify all five properties and confirm with the user if anything is ambiguous:
   - **Exact metric & direction**: what number goes up/down, tie-breakers, and hard constraints (runtime, memory, correctness, format).
   - **Soundness & anti-hacking**: no train/val leakage, no overfitting to a tiny sample, no silent fallback scores, and the **eval harness + holdout data are strictly off-limits** to Astra edits.
   - **Reproducibility**: fixed seeds or controlled variance, deterministic command line.
   - **Real baseline**: run the eval yourself first to record the verified starting score and runtime.
   - **Iteration speed**: if full eval takes too long, define both a fast proxy check and the authoritative validation command (and verify correlation).
3. If the eval is broken, leaky, or underspecified, fix or clarify it with the user **before** launching Astra.

### Phase 2: Isolate workspaces & spin up parallel Astra 6.3 threads
Never let two writable Astra threads share a directory or git checkout.
- For a git repo, create one worktree per writable thread (e.g., `git worktree add -b astra/main-1 <wt-dir>` and `git worktree add -b astra/moonshot-1 <wt-dir>`).
- For non-git folders, give each writable thread its own copied working directory.

Recommended starting topology (scale to budget and task):
1. **Main thread(s)** (`--role main`): disciplined hillclimbing — form a concrete hypothesis, make a clean scoped change, run the eval, keep improvements / revert regressions, and report the exact metric delta, modified files, and dead ends.
2. **Moonshot thread** (`--role moonshot`): explicitly instruct Astra to *"be unreasonably ambitious and try more unorthodox hypotheses"* (Astra excels at out-of-the-box ideas when explicitly told to think out of the box). Treat moonshot discoveries as an idea generator — distill what worked and **steer** the main thread to incorporate the winning mechanism cleanly.
3. **Optional fast-fork pattern**: if setup/codebase discovery is large, run one baseline Astra thread first (`run`), then `fork` it into a moonshot thread (`fork <main> <moonshot> -C <wt-moonshot> --role moonshot`) so the moonshot inherits cached context without re-reading everything.

Launch parallel threads concurrently as background `run_command` tasks (`WaitMsBeforeAsync: 500`, `NotificationTimeoutSeconds: 300`–`600`). Do **not** poll in a shell loop; let background task completion notifications wake you.

### Phase 3: Automated check-ins in intervals
Set up an automated check-in cadence using Antigravity's `schedule` tool so you report back to the user at regular intervals (e.g., every 10–15 minutes, or whatever interval the user asks for) without waiting silently for hours:
- Use `schedule` with `CronExpression` (e.g., `*/10 * * * *`) or one-shot `DurationSeconds` (e.g., `600`). Do **not** set `IsDaemon: true` for a bounded hillclimb.
- On every check-in trigger (and when threads finish):
  1. Run `codex_astra.py status` and inspect completed replies (`codex_astra.py read <label>`) or live logs of still-running background tasks.
  2. **Independently verify** any claimed improvement: inspect `git diff` in that thread's worktree (confirm the eval was untouched and no hacks were introduced) and re-run the authoritative eval yourself when promoting a new best.
  3. Check `codex_astra.py budget`.
  4. Send the user a concise, readable check-in:
     - **Leaderboard**: baseline vs current verified best vs each active thread.
     - **Plain-English progress**: what each thread (`main`, `moonshot`, etc.) tried, what worked, and what failed — translated out of raw Astra jargon.
     - **Steering actions**: any thread you just steered (or propose to steer) and why, plus any cross-pollination from moonshot → main.
     - **Quota & next check-in**: current Codex tier/usage and what runs next.
- **Cleanup**: cancel the recurring `schedule` task with `manage_task` (`Action: "kill"`) as soon as the hillclimb ends, pauses, or hits RED quota.

### Phase 4: Steer and cross-pollinate (`steer` & `fork`)
Whenever a thread drifts, overfits, hits diminishing returns, receives user feedback, or can benefit from a moonshot insight, resume its exact session with `steer` (preserving cached context):

```bash
python3 ~/.agents/skills/codex-subagent/scripts/codex_astra.py steer <label> \
  --prompt-file /tmp/steer-<label>.md
```

Or inline for short nudges:
```bash
python3 ~/.agents/skills/codex-subagent/scripts/codex_astra.py steer <label> \
  --message "Drop approach X (plateaued at 0.74). Moonshot found that <insight> jumped score to 0.79; integrate that mechanism cleanly and re-run the full eval."
```

To branch a promising thread into a new line of attack (e.g., spawning a moonshot in its own worktree):
```bash
python3 ~/.agents/skills/codex-subagent/scripts/codex_astra.py fork <src-label> <new-label> \
  -C <separate-worktree-path> --role moonshot --prompt-file /tmp/moonshot.md
```

## 3. Mode B — General Scoped Delegation

You can also use `codex_astra.py` for non-hillclimbing subagent tasks where Codex's depth or separate quota helps:
- Hard bug investigations, algorithmic design, performance optimization (`gpt-6.3-astra`, `--effort high` or `xhigh`).
- Second-opinion code reviews (`--read-only`, brief says "review only, do not edit").
- Scoped multi-file implementations or test suites in an isolated worktree.
- Fast routine probes: pass `--model gpt-6.2-sol --effort medium` when speed matters more than Astra's deep reasoning.

## 4. Command Reference

Start a new thread:
```bash
python3 ~/.agents/skills/codex-subagent/scripts/codex_astra.py run <unique-label> \
  -C <abs-workdir> --role main --prompt-file /tmp/astra-<label>.md \
  [--model gpt-6.3-astra] [--effort high] [--read-only] [--net] [--worktree]
```

Steer (resume) an existing thread:
```bash
python3 ~/.agents/skills/codex-subagent/scripts/codex_astra.py steer <label> \
  --prompt-file /tmp/steer-<label>.md [--effort xhigh]
```

Fork an existing thread into a new one:
```bash
python3 ~/.agents/skills/codex-subagent/scripts/codex_astra.py fork <src-label> <new-label> \
  -C <abs-new-workdir> --role moonshot --prompt-file /tmp/fork-<new-label>.md
```

Inspect threads and replies:
```bash
python3 ~/.agents/skills/codex-subagent/scripts/codex_astra.py status
python3 ~/.agents/skills/codex-subagent/scripts/codex_astra.py status <label>
python3 ~/.agents/skills/codex-subagent/scripts/codex_astra.py read <label> [--turn N]
```

Delete local tracking metadata (never touches git worktrees or repo files):
```bash
python3 ~/.agents/skills/codex-subagent/scripts/codex_astra.py delete <label>
```

Each `run`, `steer`, and `fork` prints one JSON summary line on stdout:
`{"label", "role", "turn", "exit", "wall_s", "thread_id", "model", "effort", "workdir", "sandbox", "usage", "error_events", "reply", "stderr"}`.
Always check `exit` and `error_events`, then read `reply` (and `stderr` on non-zero exit).

## 5. Writing Effective Astra Briefs

Astra cannot see this conversation. Write a self-contained brief to a temp file outside the repo (e.g., `/tmp/astra-<label>.md`) containing:
1. **Role preamble**:
   > "You are a headless Codex subagent (`<role>`). Nobody will answer questions; do not ask any. Do not write thread-handoff records, do not run `git commit` or `git push`, and do not spawn sub-agents unless explicitly instructed."
2. **Exact paths & commands**: absolute workspace path, key files, exact eval/test command, and current verified baseline score.
3. **Clear objective & constraints**: exact metric to optimize, hard limits (runtime, memory, determinism), which files may be edited, and which files are strictly off-limits (especially eval scripts and holdout data).
4. **Role-specific mandate**:
   - For `main`: disciplined hypothesis-driven iterations; keep only verified improvements; explain why each change helped or hurt.
   - For `moonshot`: *"Be unreasonably ambitious and try unorthodox hypotheses that the main thread wouldn't attempt. Prioritize discovering high-leverage mechanisms and report concrete findings even if rough."*
5. **Required return format**:
   - Baseline vs final score (with exact eval command output)
   - Concise summary of changes made (file paths + mechanism)
   - What was tried and failed (so other threads don't repeat dead ends)
   - Next highest-leverage hypothesis if steered for another turn

## 6. Safety & Orchestrator Boundaries

Keep on the orchestrator (never delegate to Codex subagents):
- Talking with the user, planning, eval design, and final synthesis.
- Thread-handoff logs (`thread.py`) and git checkpoints/pushes (`code_sync.py`, `git commit`, `git push`). `codex_astra.py` sets `THREAD_HANDOFF_DISABLE=1` in the subprocess environment so Codex's `thread_hook.py` Stop hook does not loop subagents, while preserving HPC cluster guard hooks.
- Secrets, credentials, destructive actions, deploys, and HPC cluster SSH/Slurm submissions.
- Verifying every claimed score or diff before presenting it as fact — treat Astra's output as an unverified draft until checked.

---

Authored by Ruidong Chen (MIT License). Inspired by OpenAI Codex CLI headless orchestration and eval-locked hillclimbing workflows.
