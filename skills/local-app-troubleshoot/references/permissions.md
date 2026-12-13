# Permission installation and boundaries

The user requested this standing diagnostic scope on October 18, 2026 for both
Codex and Claude Code, and extended the same read-only scope to Antigravity on
November 24, 2026 (Option A: rule-only plugin plus Settings UI Command Allowlist;
no hooks). `SKILL.md` and the managed instruction blocks record that scope;
runtime permissions cover only the installed, constrained helper.

From the canonical agent-skills kit, run:

```bash
python3 kit.py --only local-app-troubleshoot
python3 kit.py --apply --only local-app-troubleshoot --replace local-app-troubleshoot
```

The selected installation copies the skill to `~/.agents/skills/` and links it
into Claude Code, Codex, and Antigravity's skill directories. It preserves
unrelated configuration and backs up changed files. It adds:

- One marked authorization block in each of `~/.codex/AGENTS.md` and
  `~/.claude/CLAUDE.md`.
- One rule-only Antigravity plugin at
  `~/.gemini/config/plugins/local-app-troubleshoot/` (`plugin.json` and
  `rules/AGENTS.md`, with **no** `hooks.json` and **no** edits to
  `~/.gemini/config/config.json`).
- `~/.codex/rules/local-app-troubleshoot.rules`: allow only `python3` (or the
  install-time absolute Python executable), `-I`, the absolute installed helper
  path, and one of `discover`, `probe`, `listeners` as the command prefix.
- Claude `permissions.allow` Bash entries and matching `sandbox.excludedCommands`
  for those exact helper commands. Exclusion lets this trusted helper inspect the
  local Tailscale daemon and connect directly; it grants no other command access.

For Antigravity, configure the matching narrow runtime grants in the Antigravity
Settings UI (never hand-edit `~/.gemini/config/config.json` and never add a
`PreToolUse` auto-approve hook):
- One-time read grant `read_file(/Users/alice/.agents/skills/)` so sandboxed runs
  can read installed kit scripts through Priority-3 symlinks.
- Optional narrow Command Allowlist prefixes for
  `python3 -I /Users/alice/.agents/skills/local-app-troubleshoot/scripts/local_probe.py discover`,
  `probe`, and `listeners` (keeping local app URLs on Antigravity's own Browser
  Allowlist rather than enabling blanket origins).

The helper is trusted executable code, copied outside project workspaces. Do not
edit an installed helper, replace its interpreter, or use `--link` while relying
on its permission. Develop and test changes in the canonical kit, review the
permission boundary, then explicitly replace the copied install. Like other
user-owned command rules this is cooperative protection, not a security boundary
against an agent or process already allowed to rewrite trusted configuration.

No `curl *`, `python3 *`, `*.ts.net`, all-loopback-ports, general browser/MCP allow,
global network enablement, approval-mode change, or hooks are added. Existing
broader user permissions, if any, are preserved, not tightened by this skill.
The helper has no arbitrary command/method/header/file/config arguments. It
reads fixed machine-local inventory sources; loopback ports must come from the
local registry or current local Serve backends. HTTPS requires the exact current
Self DNS name, DNS matching only Self IPs, a current loopback proxy handler, and
normal TLS validation. It pins the resolved address and does not follow redirects,
inherit proxies, send authentication, or expose response cookies.

Only `/`, `/health`, `/healthz`, `/readyz`, `/favicon.ico`, and `/robots.txt` are
probe paths. Use the helper when those routes are known to be read-only; stop if
source or observed behavior shows a side effect. Query strings and encoded routes
are refused. Other source-verified read APIs and browser diagnostics are covered
by the user's conversational authorization, but still use ordinary tool controls.
The helper is intentionally not a general HTTP client or functional test runner.

Reload/restart Codex after adding rule files. Claude settings may update during a
session, but new global instructions and skill discovery should be verified in a
fresh session. Managed deny/ask rules, admin-required sandboxing, OS restrictions
and browser-specific consent can still require a prompt or block access. A skill
cannot suppress those controls. Do not respond by disabling them. On a blocked
diagnostic, report which layer refused it and finish the unaffected checks.

The permission wiring currently supports macOS/Linux; Windows installation reports
manual wiring rather than assuming POSIX command rules work there. Each machine
needs its own selected install; Dropbox arrival is not installation.

Sources verified October 18, 2026:

- [Codex command rules](https://learn.chatgpt.com/docs/agent-configuration/rules)
  document prefix matching, startup loading and `codex execpolicy check`.
- [Claude permissions](https://code.claude.com/docs/en/permissions) document exact
  Bash prefixes and their distinction from network and tool policies.
- [Claude sandbox exclusions](https://code.claude.com/docs/en/sandboxing#run-commands-outside-the-sandbox-with-excludedcommands)
  document command-specific unsandboxed execution and the remaining permission
  flow. Never exclude an entire interpreter.
