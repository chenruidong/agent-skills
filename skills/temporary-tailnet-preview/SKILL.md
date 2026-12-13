---
name: temporary-tailnet-preview
description: Serve a portable one-off HTML demonstration privately over the current tailnet for short-lived viewing, then retire it. Use when the user asks for a temporary tailnet preview, not for a persistent app or public site.
metadata:
  version: "1.0.0"
  author: "Ruidong Chen"
  license: "MIT"
---

# Temporary tailnet preview

Create a short-lived preview for the user to open on another computer or phone. Treat the existing task and security restrictions as binding: never use this workflow to circumvent a denied browser action, URL policy, sandbox, access check, or other restriction. Do not change Tailscale settings, ACLs, credentials, or use Funnel. Stop if the existing tailnet, Serve, HTTPS, or an appropriate port is unavailable; do not enable or install anything without separate authorization.

## Prepare

- Preserve the original artifact; use a self-contained HTML file with embedded CSS, scripts, and images where practical. Audit for unexpected relative paths or external assets, and explain any network dependency. Inspect or test it as far as the environment allows.
- Inspect existing `tailscale serve status --json` and `tailscale funnel status --json`. Do not change or remove other mappings. The helper selects an unused high port; a concurrent race remains possible, so stop if state is ambiguous. HTTPS Serve is accessible to tailnet members allowed by the existing policy, not necessarily only the owner; say so. Never claim it is public or owner-only unless verified independently.
- These one-off previews are explicitly excluded from dashboard registration by user request. They may still appear in automatic scans. Do not install a LaunchAgent, touch the dashboard registry, or disable its discovery.

## Serve and retire

Run the bundled helper from a durable agent process session, substituting the source path:

```bash
python3 ~/.agents/skills/temporary-tailnet-preview/scripts/preview.py /absolute/path/demo.html
```

The helper serves only the selected file from an ephemeral loopback HTTP server and uses a foreground `tailscale serve` HTTPS proxy. It reports a URL, supervisor PID, and UTC expiry after checking the mapping. New temporary links last one day (24 hours / 1,440 minutes) by default. Use `--minutes N` only when the user requests a different duration, from 1 to 1,440 minutes. The default applies to future previews; it does not extend an already running link. Report the URL and expiry, tell the user the viewing device needs an authorized Tailscale connection, and offer to retire early once the user says they are done. Closing a tab is not a reliable signal and does not stop serving.

Do not assume a completed GET, browser close event, or a page unload means the user is done. To retire early, verify the PID belongs to this exact helper and send it SIGINT; do not kill a process on PID alone after a long delay. On expiry or normal interruption the helper stops its own server and foreground Serve child; it does not run a global Serve reset. Inspect `tailscale serve status --json` afterward to verify its port is gone and report any stale mapping. Never remove a mapping now owned by another process. The server enforces the wall-clock deadline on every request, so a sleeping computer or delayed timer cannot serve content after expiry; a crashed supervisor stops the loopback server. A stale Serve mapping may still need manual, narrowly scoped cleanup. Never delete the original HTML.

## Verify and report

Verify the exact URL only through access permitted by the current environment; if browser access is denied, do not route around the denial. Do not mistake source inspection, stubbed tests, HTTP fetches, desktop browser testing, or emulation for an actual iPhone Safari check. State what was tested, by which environment, and what remains unverified. If the user views on a phone, have them confirm the page and controls; a server response alone does not prove the layout or interaction works. On errors or uncertain cleanup, report the exact blocker and remaining mapping without expanding permissions or changing network security.

---

Authored by Ruidong Chen (MIT License).
