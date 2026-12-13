---
name: apps-dashboard
description: Keep this Mac's apps dashboard current. It is the owner-only page at the node's bare tailnet URL (https://node.ts.net/, repo github.com/chenruidong/apps_dashboard_public) listing every web app the Mac serves, with status, links, codebase and LaunchAgent. Use whenever you create, publish, restart, update, move or remove a website or web app on this Mac that is served over the tailnet (`tailscale serve`) or runs as a local web server under a LaunchAgent. That covers a new server or `tailscale serve --https=…`, a `launchctl kickstart`/reinstall, new code in the checkout an app runs from, a changed port or path, and unpublishing. After the change, register the app and check it is up. Also use when the user asks what this machine serves, for the dashboard link, or whether a tailnet site is up.
metadata:
  version: "1.3.0"
  author: "Ruidong Chen"
  license: "MIT"
  source: "https://github.com/chenruidong/apps_dashboard_public"
---

# apps-dashboard: register, then check

The dashboard discovers apps live: each scan reads `tailscale serve`, listening ports, `ps`, LaunchAgents
and git. Status therefore updates by itself. What needs you is the **registry**
(`~/.config/apps-dashboard/registry.json`, machine-local), which holds the names, descriptions, expected
tailnet ports, the checkout when it differs from where the process runs, and apps that are not running.
Without it, a new app appears as "not registered" with a guessed name, and a stopped app may not appear
at all. Then **check**: the same scan from the terminal tells you whether the change worked.

Every command below runs `python3 ~/.agents/skills/apps-dashboard/scripts/appsd.py <command>`, written
here as `appsd <command>`. That is not a real alias, and a `D=…` shell variable breaks under zsh, so
spell the full command out in each shell call:

```bash
python3 ~/.agents/skills/apps-dashboard/scripts/appsd.py check result-viewer
```

Exit 3 from `appsd` means the dashboard is not installed on this Mac. Tell the user; install it only
when they ask (next section).

## Setting the dashboard up on a Mac

`appsd install` (only when the user asked for it on that Mac) is idempotent and stops at the first
problem. It clones github.com/chenruidong/apps_dashboard_public to `~/code/apps-dashboard` if missing. An
existing checkout is fast-forwarded only with `--update`, through code_sync, which refuses a dirty, ahead
or owned checkout. It then runs the tests and installs the LaunchAgent. The loopback port is the
installed one, else the first free of 8790-8799. It publishes the dashboard on the tailnet: at the bare
URL (443) if that is free, else on the loopback port's number. It registers the dashboard, links this
skill from the kit, registers the repo with code_sync, and runs check and scan. A port passed
explicitly (`--port`, `--https-port`) that something else uses stops the install. Ports it picks
itself never displace an existing app.

On another Mac, `appsd install` runs there. SSH between the Macs needs a password (no keys, by design),
and the user does not type passwords into agent-started terminals: never start an `ssh` (or `sudo`) that
waits for one. Give the user the exact commands to run in a terminal on that Mac instead, e.g.

```bash
python3 ~/.agents/skills/apps-dashboard/scripts/appsd.py install --update
```

and verify the result from here over the tailnet (`curl https://<node>.ts.net:<port>/healthz`).

## Macs that show each other

Each Mac's dashboard scans only that Mac, and also shows the apps of the dashboards it lists as peers,
mixed in, with a badge naming the Mac. Set it up on each Mac, each naming the other:

```bash
appsd machine "iMac"                                      # this Mac's badge
appsd peer https://host.tail000000.ts.net:8797/        # the other Mac's dashboard URL
```

(`unpeer <url>` undoes it.) Peers need apps-dashboard 1.1.0 on both Macs (`peer --help`); an older
peer shows a warning on the page. Register every app on the Mac that runs it, not by `--url` on the
other Mac. `scan` and `check` report this Mac only, so check an app on its own Mac.

## Access: trusted Tailscale accounts only

The owner controls who may use these apps by choosing which Tailscale accounts reach the tailnet: its
members and the accounts a machine is shared with. That is the only access control (owner's decision,
2026-10-22).

- Do not add secret keys, private access links, tokens, passwords or owner-only checks to a tailnet
  app. Leave existing ones, such as the dashboard's own owner check, unless the owner asks.
- Keep every app on 127.0.0.1 behind `tailscale serve`: tailnet only, never Funnel, never 0.0.0.0 or a
  LAN address. Closing other ways in, such as a container port published on all interfaces, is still
  wanted.
- To check for unexpected visitors, compare the Tailscale accounts and devices that reach an app with
  the ones the owner trusts, and report what does not match; do not block it in the app.

## Personal and family data: Mac-first

The intended users of personal Tailnet apps are the machine owner and household members. Keep useful app data private on the Mac that hosts the app. Default to Mac-side persistence rather than phone-only storage or a cloud backend, and retain enough detail for later analysis, debugging, and improvement. For example, when recording a gesture test, keep the complete test session including baseline, labels, and failed attempts, not only the score. Make app-specific recording boundaries and opt-outs clear. This preference does not authorize unrelated background collection, uploading app data to synced folders or third-party services, or widening access. Preserve existing app-specific restrictions.

## When you create or publish a site

1. Before choosing ports, run `appsd scan` to see the loopback and tailnet https ports apps already
   use, and `lsof -nP -iTCP:<port> -sTCP:LISTEN` to confirm a candidate is free (scan lists apps, not
   every listener). The bare URL (https port 443) belongs to the dashboard. Give each app its own https port; the house
   convention is https port = loopback port (result-viewer: 8766 → 127.0.0.1:8766).
2. Serve on 127.0.0.1 only, with no key, token or owner check of its own (see Access above). Keep
   Host-header and same-origin checks: they stop DNS rebinding and cross-site writes and are not
   access control. An app that needs to know the caller reads `Tailscale-User-Login`, which serve
   sets and strips from clients. Publish it with
   `tailscale serve --bg --https=<p> http://127.0.0.1:<port>`. A persistent site gets a LaunchAgent
   (RunAtLoad + KeepAlive, log in `~/Library/Logs/<name>.log`); without one the dashboard warns.
3. Register it:
   ```bash
   appsd register <id> --port <loopback port> --name "<Name>" --description "<one line: what it is for>"
   ```
   `<id>` is a lowercase slug, normally the repo name. When the app is running, `register` fills in
   `repo`, `launchd` and `https_port` and prints what it detected. Pass them explicitly
   (`--repo`, `--launchd`, `--https-port`) when it is not running yet, or when it runs a deployed copy
   outside its checkout. Use `--on-demand` for an app that is normally stopped and started on request;
   it then shows as idle rather than down.
4. `appsd check <id> --wait 20`, then give the user both the app's tailnet URL and the dashboard URL.

## An app served by another machine

If that machine runs a dashboard listed as a peer, its apps show here already: register the app there.
Otherwise, to list it here anyway (status and link only): `appsd register <id> --url <its URL> --name
"<Name>" --machine <Machine>`, no `--port`. The dashboard probes that URL; nothing else is known about it.

## Mac mini: direct serving for every tailnet app

On `host.tail000000.ts.net`, the user selected native direct serving for all
current and future tailnet apps on October 17, 2026:
`Tailscale Serve -> app's own 127.0.0.1 port`. Preserve existing HTTPS URLs;
for new apps, choose unused ports after scanning. Keep one LaunchAgent per app.

Do not route new apps through PrivateAppGateway or add `--via` on this Mac.
If an app needs Host, Origin or authentication adaptation, add native private
Serve support to the app, preserving its intended user restrictions. Apps which
check identity must receive Serve's identity headers. Shared-user/tagged-device
access relies on network permissions (see Access); do not impose an owner-only
restriction. Routes remain private, never Funnel.

The four migrated routes are ElectroGUI 8443 -> 8790, Track Atlas 8765 -> 8765,
Work in focus 9876 -> 8793, and My apps 9898 -> 8794. ElectroGUI is configured
with `--tailnet-origin https://host.tail000000.ts.net:8443`; Mac-local links
use 8790. PrivateAppGateway's old ports 8800 and 8810 are retired. The separate
Track Atlas Cloudflare sharing workflow is outside this tailnet convention.

For an existing registry entry, `register <id> --via 0 --no-detect` removes a
legacy gateway field without changing other metadata. Verify through the real
HTTPS homepage and read-only data API; a successful loopback check alone cannot
verify identity handling. Run `appsd check` after each deployment/routing change.

On another Mac, preserve its current topology unless its user requests migration.
A legacy gateway there can still be described with `--via <gateway-port>`.

## When you restart or update one

- After `launchctl kickstart -k gui/$(id -u)/<label>`, a reinstall, or a restart of any kind:
  `appsd check <id> --wait 20`.
- After new code lands in the checkout an app runs from, check it too. The warning "running since
  before HEAD … was committed: restart to pick it up" means the process still runs the old code.
  Restart it, unless the user said not to; then tell them.
- If the port, path, LaunchAgent label or checkout changed, re-run `register <id>` with the new
  values (`--launchd ""` etc. removes a field) before `check`.
- If you changed apps-dashboard itself: run its tests, then `appsd launchagent restart`, then
  `appsd check apps-dashboard --wait 20`.

## When you remove one

Unpublish it (`tailscale serve --https=<p> off`) and stop or uninstall its LaunchAgent. Then
`appsd unregister <id>`, and run `appsd scan` to confirm it is gone.

## Reading `check`

Exit 0 means up (or idle, for an on-demand app). Exit 1 means at least one `✗` problem, for example:
- the backend does not answer;
- the tailnet URL answered 502 (`tailscale serve` with nothing behind it);
- not published on the registered https port (the fix command is printed);
- the LaunchAgent is not loaded, or its last exit was non-zero (`check` prints the log paths;
  read the log).

Fix the problem and check again. `!` lines are warnings and do not fail the check: uncommitted or
unpushed code, a stale process, no LaunchAgent, a listener on all interfaces, Funnel on. Mention the
ones that matter to the user. `--strict` makes warnings fail too.

## Rules

- Never put a secret (a `?token=` URL, a password) in `--path`, `--description` or `--name`: the page
  displays them. Command lines and log tails are shown with `--token`/`--password`/`?token=`-style
  values replaced by •••, but that is a safety net, not a place to keep secrets.
- The dashboard is read-only and re-reads the registry on every scan. Do not restart it after
  `register`; the page shows the change within 30 s, or at once with Refresh.
- Do not hand-edit `registry.json` while scripting; use `register` / `unregister` / `ignore <port>`
  (`ignore` hides an unregistered local listener that is not an app).
- Never bind a site to 0.0.0.0 or a LAN address, and never turn on Funnel unless the user asks.

---

Authored by Ruidong Chen (MIT License). Companion skill for [apps-dashboard](https://github.com/chenruidong/apps_dashboard_public).
