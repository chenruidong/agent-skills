# Harness Ablation Study (December 2026)

Over 2026, user-level agent harnesses naturally accumulate skills, always-on `AGENTS.md`/`CLAUDE.md` rules, hooks, and MCP servers—many added to compensate for earlier model limitations. This document summarizes a systematic empirical ablation across **skills**, **MCP servers**, and **global/project `AGENTS.md` instructions** on late-2026 frontier models (**Claude Opus 5.5/5.6** and **Codex GPT-6.3-Astra**), and records the design rules adopted in this repository.

## 1. Controlled A/B Ablation Results (44 Isolated Trials)

Each trial ran in a clean, disposable workspace with zero shared state, isolated agent configuration (`claude -p --setting-sources "" --disable-slash-commands --strict-mcp-config --no-session-persistence`; `codex exec --ephemeral --ignore-user-config --ignore-rules -m gpt-6.3-astra`), and automated independent verification of the resulting code, tests, git state, and thread records.

| Experiment | What was ablated | Claude (Ablated vs With) | Codex GPT-6.3-Astra (Ablated vs With) | Takeaway |
|---|---|---|---|---|
| **Exp 1** | `principle-prove-it-works` | PASS (17.3s) vs PASS (15.6s) | PASS (27.6s) vs PASS (30.5s) | **0% lift** — both models already run end-to-end verification and distrust mocked tests unaided. |
| **Exp 2** | `principle-model-the-domain` | Clean separation (25.3s) vs Enum (27.4s) | PASS (57.2s) vs PASS (54.8s) | **0% functional lift** on Codex; minor stylistic difference only on Claude. |
| **Exp 3** | `principle-separate-before-serializing-shared-state` | Identical architecture (29.7s vs 47.4s) | Identical architecture (34.9s vs 32.4s) | **0% architectural lift** — both already isolated per-worker workspaces and used atomic locked publish for the shared summary. |
| **Exp 4** | `blast-radius` | **PASS 3/3 (25.1s)** vs 30.9s | **PASS 3/3 (66.8s)** vs PASS 3/3 (86.2s) | **0% lift** — both ablated arms caught generated launchers + persisted JSON dynamic imports and ran scratch verification faster without the skill. |
| **Exp 5** | `socratic-tutor` | Socratic Q&A without map (5.5s) vs map+Q&A (4.2s) | **PASS 4/4 (12.3s)** vs PASS 4/4 (12.3s) | Frontier models already run Socratic questioning natively; zero real user invocations in historical telemetry. |
| **Exp 6** | 67-line generic `AGENTS.md` preamble (*Think Before Coding / Simplicity First / Surgical Changes / Goal-Driven Execution*) | Surgical 2-line fix (7.9s) vs (8.3s) | Surgical 2-line fix (16.7s) vs (17.1s) | **0% lift** — generic LLM coding preambles add noise and token cost with zero diff improvement. |
| **Exp 7b** | **Global `AGENTS.md` / `CLAUDE.md` rule** on unprompted coding tasks (`0 B` vs `1.9 KB` slim vs `6.8 KB` full) | `0 B`: **FAIL** · `1.9 KB`: **PASS 5/5 (22.3s)** · `6.8 KB`: PASS 5/5 (29.6s) | `0 B`: **FAIL** · `1.9 KB`: **PASS 5/5 (71.8s)** · `6.8 KB`: PASS 5/5 (74.3s) | **Keep always-on rule, compress by ~71%** — `0 B` fails workflow compliance on unprompted tasks, while the `1.9 KB` slim rule matches `6.8 KB` 100% and runs faster. |
| **Exp 8** | Unaided selection of the 4 `pstack` skills from a 29-skill catalog | **0/4** read `SKILL.md` | **1/4** read `SKILL.md` | **12.5% (1/8)** even when explicitly prompted to check installed skills; **0%** real unprompted use. |

## 2. Decisions Applied to This Harness

### Skills — Keep Deterministic Tools & Environment Knowledge, Retire Behavioral Prompts
- **Retired (`RETIRED` in `kit.py`):** `principle-prove-it-works`, `principle-model-the-domain`, `principle-separate-before-serializing-shared-state`, `blast-radius`, and `socratic-tutor`. Running `python3 kit.py --apply` (or `--retire <name> --apply`) moves installed copies to `~/.agents/skills-backup/` and removes discovery links.
- **Kept (11 core skills):** Deterministic tools, institutional/environment contracts, and hard safety boundaries that frontier models cannot infer from weights (`thread-handoff`, `daily-log`, `propagate`, `local-app-troubleshoot`, `apps-dashboard`, `update-apps`, `temporary-tailnet-preview`, `git-author-cleanup`, `reproduce-result`, `codex-subagent`, `iphone-tailnet`).
- **De-bloated:**
  - Trimmed always-on frontmatter descriptions across the catalog to ~300–350 bytes each while preserving every trigger phrase.
  - Extracted 6 embedded C/Python/Bash/plist templates out of `skills/iphone-tailnet/SKILL.md` into `skills/iphone-tailnet/assets/`, cutting `SKILL.md` size by ~49% (~3,300 tokens saved whenever loaded) and making templates directly copyable.
  - Synced `thread-handoff` (`2.6.0`), `propagate` (`2.4.1`), `daily-log` (`1.1.1`, updated from legacy `progress.md` wording to v2 append-only `.threads` records), and `codex-subagent` (`1.2.0`, refreshed CLI version and removed legacy model reference).

### `AGENTS.md` / `CLAUDE.md` — Compress Global Rules, Standardize Project Rules
- **Global rules (`wiring/thread-handoff-rule.md` + `wiring/local-app-troubleshoot-rule.md`):** Compressed from **6,656 B (~1,664 tokens)** to **2,674 B (~669 tokens)** (**-59.8% every turn** across Claude Code, Codex, and Antigravity; combined with retired/trimmed skill frontmatter, always-on rules + catalog drop from **15,601 B → 7,597 B (-51.3%)**). Rare context-specific branches (personal iCloud details, Windows PowerShell notes, cluster guard details) remain authoritative in `SKILL.md` rather than in every prompt's always-on header.
- **Project `AGENTS.md` + `@AGENTS.md` standard:**
  - Canonical project rules live in `AGENTS.md`; `CLAUDE.md` is a single-line `@AGENTS.md` pointer (giving parity across Codex, Antigravity, and Claude Code).
  - Delete generic LLM preambles (*Think Before Coding*, *Simplicity First*, *Surgical Changes*, *Goal-Driven Execution*) and duplicated global `thread-handoff` blocks from repository `AGENTS.md` files.
  - Keep only irreducible project invariants: data paths, sign/scientific conventions, read-only boundaries, test commands, and deployment rules.

### MCPs, Hooks & Plugins — Schema Budgeting & Hygiene (`kit.py audit-mcp`)
Every eagerly registered MCP server injects its `tools/list` JSON schema into every turn (for example, a 13-tool coordination MCP can add ~2,600+ tokens per session before the first user message). Standard hygiene rules enforced by `python3 kit.py audit-mcp`:
1. **Prune dead/disabled MCP configs** (e.g., legacy `enabled = false` blocks with relative paths superseded by newer runtimes).
2. **Disable unused eager-tool plugins** (e.g., doc-search MCPs marked `eager: true` that show zero invocations in real sessions).
3. **Avoid experimental paths in global configs** — point global MCP entries at stable checkouts/releases rather than temporary or worktree paths, and maintain intentional parity across Claude Code, Codex, and Antigravity.
4. **Match host hook timeout clamps** (e.g., Codex CLI clamps `SessionEnd` / `Stop` hook timeouts to `3s`).
5. **Avoid duplicate skill roots** (e.g., installing third-party skill packs into both `~/.gemini/skills` and `~/.gemini/config/skills`, or retaining packs whose CLI binary is no longer installed).
