## Local web app diagnostics (standing user authorization)

Read-only diagnostics of web apps served on this machine and verified local Tailscale Serve aliases are preauthorized across Claude Code, Codex, and Antigravity (`local-app-troubleshoot` skill; prefer `python3 -I <home>/.agents/skills/local-app-troubleshoot/scripts/local_probe.py`). Prove tailnet targets belong to this host; a `.ts.net` suffix alone is insufficient. Live writes, restarts, deploys, network/auth changes, and other hosts require task authorization. Keep tool/OS/TLS/auth controls in force.
