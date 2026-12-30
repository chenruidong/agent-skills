# Agent Skills Catalog

Portable `SKILL.md` playbooks, lean always-on `AGENTS.md` wiring, and deterministic helper tools compatible with **Claude Code**, **OpenAI Codex CLI**, and **Google Antigravity (`agy`)**.

> **Runtime isolation note:** Skills live under `skills/<name>/SKILL.md` (not `.agents/skills/` or `.claude/skills/`), so opening an agent inside this repository does not shadow or double-load installed user-level skills in `~/.agents/skills/`.

## Active Skills (11)

Original skills in this repository are released under the [MIT License](LICENSE) (`Copyright (c) 2026 Ruidong Chen`). Following the [December 2026 empirical harness ablation](docs/harness-ablation-2026-12.md), this catalog keeps deterministic tools, environment/safety contracts, and structured workflows that frontier models cannot infer from weights, and retires generic behavioral prompting skills.

| Skill | Version | Purpose |
|---|---|---|
| [`thread-handoff`](skills/thread-handoff/SKILL.md) | `2.6.0` | Append-only cross-machine/cross-agent `.threads` records, verbatim request logging, and `code_sync.py` Git leases |
| [`daily-log`](skills/daily-log/SKILL.md) | `1.1.1` | Per-day HTML work log and narrative built from append-only `.threads` records |
| [`propagate`](skills/propagate/SKILL.md) | `2.4.1` | Asynchronous multi-Mac skill rollout and per-agent verification over Dropbox (no SSH) |
| [`local-app-troubleshoot`](skills/local-app-troubleshoot/SKILL.md) | `1.0.0` | Preauthorized read-only local & Tailscale Serve diagnostics via isolated `local_probe.py` |
| [`apps-dashboard`](skills/apps-dashboard/SKILL.md) | `1.3.0` | Register and verify local/Tailscale Serve web apps with [apps_dashboard_public](https://github.com/chenruidong/apps_dashboard_public) |
| [`update-apps`](skills/update-apps/SKILL.md) | `1.2.0` | Safe fast-forward updates and restart/deploy checks for dashboard-registered local apps |
| [`temporary-tailnet-preview`](skills/temporary-tailnet-preview/SKILL.md) | `1.0.0` | Ephemeral, deadline-enforced Tailscale Serve preview for one-off HTML demos |
| [`git-author-cleanup`](skills/git-author-cleanup/SKILL.md) | `1.0.0` | Audited, backup-first Git history rewrite removing unwanted attribution trailers |
| [`reproduce-result`](skills/reproduce-result/SKILL.md) | `1.5.0` | Trace an existing figure/statistic to empirical input and build an independent HTML explainer |
| [`codex-subagent`](skills/codex-subagent/SKILL.md) | `1.2.0` | Headless Codex CLI (`gpt-6.3-astra`) orchestration, quota checks, parallel hillclimbing, and `steer`/`fork` |
| [`iphone-tailnet`](skills/iphone-tailnet/SKILL.md) | `1.1.0` | Deploy, launch, and screenshot iOS apps over Tailscale via single-interface Bonjour + TCP relay (`assets/`) |

## Retired Skills (Ablated Dec 2026)

Marked in `kit.py`'s `RETIRED` table so `python3 kit.py --apply` (or `--retire <name> --apply`) cleanly backs up and removes them across Claude Code, Codex, and Antigravity:

- `principle-prove-it-works` — 0 real invocations; 0% lift on frontier models (Claude Opus 5.5/5.6 & Codex GPT-6.3-Astra already verify real outputs unaided).
- `principle-model-the-domain` — 0 real invocations; redundant with frontier model domain modeling.
- `principle-separate-before-serializing-shared-state` — 0 real invocations; 0% architectural lift.
- `blast-radius` — 0% lift (ablated runs matched 3/3 non-grep recall & scratch execution faster without the skill).
- `socratic-tutor` — 0 real user invocations; frontier models natively run Socratic tutoring when asked.

See [`docs/harness-ablation-2026-12.md`](docs/harness-ablation-2026-12.md) for the full 44-trial empirical benchmark, global `AGENTS.md` compression study (**6,656 B → 2,674 B**, **-59.8% always-on rules**; **-51.3%** combined with catalog frontmatter, verified 100% unprompted compliance), and MCP hygiene guidelines.

## Installing, Retiring, and Auditing

```bash
python3 kit.py                                  # dry-run status
python3 kit.py --apply                          # install active skills, slim AGENTS.md wiring, and retire ablated skills
python3 kit.py --apply --replace thread-handoff # update an already-installed skill and global rule block
python3 kit.py audit-mcp                        # read-only audit of MCP configs, hook timeouts, and duplicate skill roots
```

Or install a single skill manually:

```bash
SKILL=local-app-troubleshoot
cp -R "skills/$SKILL" "$HOME/.agents/skills/$SKILL"
ln -s "$HOME/.agents/skills/$SKILL" "$HOME/.claude/skills/$SKILL"        # Claude Code
ln -s "$HOME/.agents/skills/$SKILL" "$HOME/.codex/skills/$SKILL"         # OpenAI Codex CLI
ln -s "$HOME/.agents/skills/$SKILL" "$HOME/.gemini/config/skills/$SKILL" # Google Antigravity
```
