# Agent Skills Catalog

Portable `SKILL.md` playbooks, verification principles, and deterministic helper tools compatible with **Claude Code**, **OpenAI Codex**, and **Google Antigravity**.


## Provenance & Licensing

Original skills in this repository are released under the [MIT License](LICENSE) (`Copyright (c) 2026 Ruidong Chen`). Vendored or adapted third-party skills carry their upstream `LICENSE` files inside their respective skill directories (`skills/socratic-tutor/LICENSE`, `skills/blast-radius/LICENSE`, and `skills/principle-*/LICENSE`).

| Skill | Author / Maintainer | License | Provenance / Upstream Source |
|---|---|---|---|
| [`thread-handoff`](skills/thread-handoff/SKILL.md) | Ruidong Chen | `MIT` | Original |
| [`daily-log`](skills/daily-log/SKILL.md) | Ruidong Chen | `MIT` | Original |
| [`propagate`](skills/propagate/SKILL.md) | Ruidong Chen | `MIT` | Original |
| [`git-author-cleanup`](skills/git-author-cleanup/SKILL.md) | Ruidong Chen | `MIT` | Original |
| [`local-app-troubleshoot`](skills/local-app-troubleshoot/SKILL.md) | Ruidong Chen | `MIT` | Original |
| [`apps-dashboard`](skills/apps-dashboard/SKILL.md) | Ruidong Chen | `MIT` | [Original](https://github.com/chenruidong/apps_dashboard_public) |
| [`update-apps`](skills/update-apps/SKILL.md) | Ruidong Chen | `MIT` | Original |
| [`temporary-tailnet-preview`](skills/temporary-tailnet-preview/SKILL.md) | Ruidong Chen | `MIT` | Original |
| [`reproduce-result`](skills/reproduce-result/SKILL.md) | Ruidong Chen | `MIT` | Original |
| [`codex-subagent`](skills/codex-subagent/SKILL.md) | Ruidong Chen | `MIT` | Original (inspired by headless subagent & hillclimbing loops) |
| [`iphone-tailnet`](skills/iphone-tailnet/SKILL.md) | Ruidong Chen | `MIT` | [Original (inspired by Kevin Paterson's Tailscale iOS guide)](https://dev.to/kvnpt/how-to-remotely-iterate-deploy-your-sideloaded-ios-apps-over-tailnet-jak) |
| [`blast-radius`](skills/blast-radius/SKILL.md) | Lauren Tan (lightly adapted) | `MIT` | [Adapted third-party (Lauren Tan's pstack)](https://github.com/cursor/plugins/tree/faa9c56d0f8034ef75948c7f0dc411ff2d950251/pstack/skills/blast-radius) |
| [`principle-prove-it-works`](skills/principle-prove-it-works/SKILL.md) | Lauren Tan (lightly adapted) | `MIT` | [Adapted third-party (Lauren Tan's pstack)](https://github.com/cursor/plugins/tree/faa9c56d0f8034ef75948c7f0dc411ff2d950251/pstack/skills/principle-prove-it-works) |
| [`principle-model-the-domain`](skills/principle-model-the-domain/SKILL.md) | Lauren Tan (lightly adapted) | `MIT` | [Adapted third-party (Lauren Tan's pstack)](https://github.com/cursor/plugins/tree/faa9c56d0f8034ef75948c7f0dc411ff2d950251/pstack/skills/principle-model-the-domain) |
| [`principle-separate-before-serializing-shared-state`](skills/principle-separate-before-serializing-shared-state/SKILL.md) | Lauren Tan (lightly adapted) | `MIT` | [Adapted third-party (Lauren Tan's pstack)](https://github.com/cursor/plugins/tree/faa9c56d0f8034ef75948c7f0dc411ff2d950251/pstack/skills/principle-separate-before-serializing-shared-state) |
| [`socratic-tutor`](skills/socratic-tutor/SKILL.md) | Jane Street Group, LLC | `MIT` | [Vendored third-party (Jane Street)](https://github.com/janestreet/agent_skills/blob/45a7e47ad18b692e0df94df5619bc38b482f3d51/socratic-tutor/SKILL.md) |

## Installing a Skill

Copy or symlink any `skills/<name>` directory into `~/.agents/skills/<name>`, then expose it to the agents you use:

```bash
SKILL=blast-radius
cp -R "skills/$SKILL" "$HOME/.agents/skills/$SKILL"
ln -s "$HOME/.agents/skills/$SKILL" "$HOME/.claude/skills/$SKILL"        # Claude Code
ln -s "$HOME/.agents/skills/$SKILL" "$HOME/.codex/skills/$SKILL"         # OpenAI Codex CLI
ln -s "$HOME/.agents/skills/$SKILL" "$HOME/.gemini/config/skills/$SKILL" # Google Antigravity
```
