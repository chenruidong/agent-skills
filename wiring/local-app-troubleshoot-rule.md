## Local web app diagnostics (standing user authorization)

For troubleshooting or verification of apps served on this machine, use the
`local-app-troubleshoot` skill. Codex, Claude Code, and Antigravity are authorized to inspect
app source/configuration, bounded logs, listeners/processes, local Tailscale
identity and Serve routes; perform read-only HTTP and browser checks of verified
local services and their tailnet aliases; and run isolated tests with synthetic
fixtures. Do not ask again for this diagnostic scope. Prove tailnet destinations
belong to this host; a `.ts.net` suffix alone is insufficient.

Prefer `python3 -I <home>/.agents/skills/local-app-troubleshoot/scripts/local_probe.py`
with the absolute home path for saved narrow command permissions. Live data
writes, restarts, installs/deploys, network/auth changes, external side effects,
and other hosts require authorization from the current task. Existing task
authorization counts; do not request it twice. Keep tool/OS/managed controls,
authentication and TLS checks in force. If a policy blocks an allowed diagnostic,
report the actual limitation instead of broadening permissions or bypassing it.
