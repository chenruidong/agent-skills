---
name: iphone-tailnet
description: Build, install, launch and screenshot iOS apps on an iPhone from a Mac over Tailscale when the phone is on another network. Use when setting up the tailnet relay for a phone, deploying to a remote iPhone, or troubleshooting `xcrun devicectl` showing a phone as unavailable or "peer no longer reachable".
metadata:
  version: "1.1.0"
  author: "Ruidong Chen"
  license: "MIT"
  inspired_by: "https://dev.to/kvnpt/how-to-remotely-iterate-deploy-your-sideloaded-ios-apps-over-tailnet-jak"
---

# Xcode → iPhone over Tailscale

Xcode and `devicectl` can reach an iPhone wirelessly only when it is on the same LAN. This self-contained setup lets a Mac build, install, launch, and screenshot apps on an iPhone from anywhere over Tailscale.

It has two small parts:

- **`advertise.c`**: re-advertises the phone's own `_remotepairing._tcp` Bonjour record plus a spoofed `.local` A record on **one LAN interface only**, pointing to the Mac.
- **`tunnel_relay.py`**: listens on that LAN address for the phone's pairing port and dynamic tunnel ports, accepts connections **only from this Mac's own local IPv4 addresses** (blocking other LAN hosts), and forwards bytes to the phone's Tailscale IP.

The relay only moves bytes. Pairing and the developer tunnel remain end-to-end encrypted between Xcode and the phone.

> **LAN privacy note:** Because `advertise.c` multicasts mDNS on the Mac's LAN interface (`BIND_IF`), other hosts on that LAN can observe `SPOOF_HOSTNAME`, `INSTANCE`, and `PAIR_TXT` (including `identifier` and `authTag`). Use a **generic, non-identifying** `SPOOF_HOSTNAME` (e.g. `iphone-tailnet.local`, never your real name), and **stop the LaunchAgent on untrusted or shared LANs** (public Wi-Fi, campus/office networks) if you do not want your phone's `_remotepairing._tcp` presence advertised there: `launchctl bootout gui/$UID/local.iphone-tailnet`. `tunnel_relay.py` rejects non-local TCP peers so LAN hosts cannot traverse the Tailscale relay.

Based on [this guide](https://dev.to/kvnpt/how-to-remotely-iterate-deploy-your-sideloaded-ios-apps-over-tailnet-jak), generalised to follow dynamic TCP tunnel ports (see [Why it's built this way](#why-its-built-this-way-dont-simplify-these)). All scripts and templates live in [`assets/`](#files-assets) beside this file — no external repositories or machine-specific scripts are required.

## Layout on disk

- **Scripts:** `~/.local/share/iphone-tailnet/` (`relay.sh`, `advertise.c`, `tunnel_relay.py`, plus the compiled `advertise` binary)
- **Per-phone config, log & state:** `~/.config/iphone-tailnet/` (default settings file `~/.config/iphone-tailnet/device.env`; override with `IPHONE_TAILNET_CONF` for additional phones)
  - `device.env` — phone's Tailscale IP, Bonjour instance name, pairing port, and TXT record (**contains the phone's pairing `authTag`: `chmod 600`, and never print, paste, or commit it**)
  - `relay.log` — stdout/stderr log next to `device.env`
  - `last-tunnel-port` — saved tunnel port counter next to `device.env`
- **LaunchAgent:** `~/Library/LaunchAgents/local.iphone-tailnet.plist`

## Setting it up for a phone

1. **Prerequisites on both devices:**
   - Install Tailscale on the Mac and the iPhone, signed into the same tailnet. Note the phone's Tailscale IPv4 address (`tailscale status`).
   - Enable Developer Mode on the iPhone (`Settings → Privacy & Security → Developer Mode`).
   - Pair the phone with Xcode over USB once on the Mac, and check **"Connect via network"** in Xcode's *Devices and Simulators* window.
   - Note the phone's UDID: `xcrun devicectl list devices`.
   - Ensure full Xcode (not just Command Line Tools) is installed on the Mac.

2. **Install the relay scripts:**
   Create `~/.local/share/iphone-tailnet/` and copy `relay.sh`, `advertise.c`, and `tunnel_relay.py` from [`assets/`](#files-assets), then `chmod +x ~/.local/share/iphone-tailnet/relay.sh ~/.local/share/iphone-tailnet/tunnel_relay.py`. (`relay.sh` compiles `advertise.c` automatically with `clang` on first run.)

3. **Capture the phone's Bonjour record** from a Mac on the phone's own Wi-Fi network, with the phone awake:
   ```bash
   dns-sd -B _remotepairing._tcp local.                    # note the Instance Name
   dns-sd -L "<instance>" _remotepairing._tcp local.       # note the port and TXT key=value pairs
   ```
   If this Mac isn't on the phone's network, ask the user to run those two commands on a Mac that is, and write the values straight into `device.env` without echoing `PAIR_TXT` to logs.

4. **Check how the phone opens its tunnel:**
   - With the phone on the same LAN as the Mac, run any `devicectl` command against it (e.g. `xcrun devicectl device info details --device <UDID>`), then run:
     ```bash
     /usr/bin/log show --last 5m --predicate 'process == "remotepairingd" AND eventMessage CONTAINS "tunnel endpoint"'
     ```
   - Note the port numbers and whether they climb by one each connection.
   - Many iPhones use **TCP ports on an incrementing counter** (e.g. 64250, 64251, …), which `tunnel_relay.py` handles out of the box.
   - If your phone uses **UDP** or a different port scheme (the original article's phone used UDP on 55xxx), adapt the forwarder to UDP for that range before assuming TCP.

5. **Create the settings file:**
   `mkdir -p ~/.config/iphone-tailnet && chmod 700 ~/.config/iphone-tailnet`, create `~/.config/iphone-tailnet/device.env` from `assets/`, and `chmod 600 ~/.config/iphone-tailnet/device.env`:
   - `PHONE_IP`: the phone's Tailscale IPv4 address
   - `SPOOF_HOSTNAME`: a **generic, non-identifying** unused `<name>.local` hostname (e.g. `iphone-tailnet.local`, not your real name — it is broadcast via mDNS on the Mac's LAN)
   - `INSTANCE`, `PAIR_PORT`, `PAIR_TXT`: from step 3
   - `TUNNEL_PORT_GUESS`: near the tunnel port from step 4 (the relay tracks it from there)
   - `BIND_IF` / `BIND_IP` *(optional)*: leave unset for a single phone; set to pin a specific LAN interface or IP alias

6. **Install and start the LaunchAgent:**
   - Write `~/Library/LaunchAgents/local.iphone-tailnet.plist` from `assets/`, replacing `/Users/YOU` with your actual `$HOME`.
   - Load it:
     ```bash
     launchctl bootstrap gui/$UID ~/Library/LaunchAgents/local.iphone-tailnet.plist
     ```
   - On untrusted or shared LANs (public Wi-Fi, campus/office networks), stop the LaunchAgent when not needed so your phone's `_remotepairing._tcp` record isn't broadcast to other hosts on that subnet:
     ```bash
     launchctl bootout gui/$UID/local.iphone-tailnet
     ```

7. **Verify:**
   Move the phone off the Mac's LAN (e.g. another Wi-Fi network with Tailscale active). Check:
   ```bash
   export DEVELOPER_DIR=/Applications/Xcode.app/Contents/Developer
   xcrun devicectl list devices | grep <UDID>
   ```
   It should report `available` or `connected`. Try installing a build.

### Running relays for more than one phone on one Mac

Each relay binds to an IPv4 address on the Mac's LAN interface. Two phones with the same pairing port or overlapping 160-port tunnel windows will collide if they share an IP.

- **Simple option:** keep separate plists/configs (`~/.config/iphone-tailnet/<phone>/device.env` via `IPHONE_TAILNET_CONF`) and only run one at a time (`launchctl bootout` / `bootstrap`).
- **Simultaneous option:** add an IP alias on the LAN interface (`sudo ifconfig en0 alias <unused-lan-ip> 255.255.255.255`) and set `BIND_IP=<unused-lan-ip>` in the second phone's `device.env`, with its own generic `SPOOF_HOSTNAME`, `IPHONE_TAILNET_CONF`, log path, and LaunchAgent label.

## Day-to-day use

Every `xcrun` call needs full Xcode selected (otherwise you get `unable to find utility "devicectl"`):

```bash
export DEVELOPER_DIR=/Applications/Xcode.app/Contents/Developer
D=<PHONE_UDID>

# check reachability ("available" or "connected")
xcrun devicectl list devices | grep "$D"

# build (Release, automatic signing) and install
xcodebuild -project MyApp.xcodeproj -scheme MyApp -configuration Release \
  -destination 'generic/platform=iOS' -derivedDataPath build/dd -allowProvisioningUpdates build
xcrun devicectl device install app --device "$D" build/dd/Build/Products/Release-iphoneos/MyApp.app

# launch; pass app arguments after `--` (without `--`, devicectl rejects -Flags)
xcrun devicectl device process launch --device "$D" --terminate-existing com.example.myapp -- -SomeFlag value

# capture a screenshot and shrink it before inspecting
xcrun devicectl device capture screenshot --device "$D" --destination /tmp/shot.png
sips -Z 900 /tmp/shot.png
```

A ready-to-adapt `deploy.sh` is included at [`assets/deploy.sh`](assets/deploy.sh).

Things to expect:
- **The first install after a while away fails, then the retry works.** The phone's tunnel port counter has moved past the relay's 160-port window; the failed attempt prints the new port to `remotepairingd`'s log, the relay slides its window, and the retry succeeds. That is why `deploy.sh` retries once.
- **"Installed but not launched":** the phone is locked. Unlock it or tap the app icon on the home screen.
- **"Peer no longer reachable":** usually transient; retry once.
- **Automated visual verification:** you can't tap the screen remotely. Add launch-argument hooks in your app (read via `UserDefaults` / `ProcessInfo.processInfo.arguments`) to open specific screens or trigger states, then capture a screenshot with `devicectl device capture screenshot` and delete temporary screenshots when done.

## When the phone shows as unavailable

Check these in order:

1. **Is the relay running?**
   ```bash
   launchctl print gui/$UID/local.iphone-tailnet | grep state
   tail -30 ~/.config/iphone-tailnet/relay.log
   ```
   Restart with `launchctl kickstart -k gui/$UID/local.iphone-tailnet`. If the LAN interface has no IPv4 address, the relay exits until the network returns.
2. **Is the phone on Wi-Fi with Tailscale active?**
   Check `tailscale ping <PHONE_IP>`. When an iPhone is on cellular only, its `_remotepairing._tcp` port is closed. iOS can also suspend the Tailscale VPN in the background — open the Tailscale app on the phone to wake it.
3. **Did the phone switch Wi-Fi networks?**
   Its Bonjour `authTag` can rotate. Recapture `INSTANCE`, `PAIR_PORT`, and `PAIR_TXT` (setup step 3), update `device.env`, and kickstart the LaunchAgent.
4. **Did the phone reboot?**
   After a reboot, iOS needs one USB connection to a Mac running Xcode to stage its developer disk image again. Once staged, Tailscale deploys work again.
5. **Inspect `remotepairingd`'s log:**
   ```bash
   /usr/bin/log show --last 10m --predicate 'process == "remotepairingd"'
   ```
   Use the full `/usr/bin/log` path (in zsh, `log` is a shell builtin). Look for `Got tunnel endpoint` lines and connection errors.

## Why it's built this way (don't "simplify" these)

- **Bonjour doesn't cross Tailscale.** Xcode discovers network phones via `_remotepairing._tcp` mDNS, so the Mac re-advertises the phone's record (exact instance name and TXT) with a generic spoofed `.local` hostname resolving to the Mac's own LAN IP.
- **`advertise.c` is used instead of `dns-sd -P`.** `dns-sd -P` advertises on every interface, which causes `remotepairingd` to connect via container/bridge interfaces where the relay isn't listening and fail. `advertise.c` binds the record and service to a single `en*` interface index.
- **`tunnel_relay.py` rejects non-local peers.** Because the relay listens on the Mac's LAN IP (`MAC_IP`), `handle()` verifies `peername[0]` belongs to this Mac (`self.allowed_peers`: `BIND_IP`, `127.0.0.1`, and all IPv4 addresses on `BIND_IF`) before opening a Tailscale connection, preventing other LAN hosts from probing or bridging into your remote iPhone.
- **The relay follows the tunnel port dynamically.** Many iPhones allocate tunnel ports on a counter wrapping across `49152–65535`. `tunnel_relay.py` listens on `PAIR_PORT` plus the next 160 ports after the last observed tunnel port, tails `/usr/bin/log stream` for `remotepairingd`'s `Got tunnel endpoint '…:PORT'` lines to slide the window, and persists the last port in `last-tunnel-port`.
- **`relay.sh` exits if either child dies.** macOS ships bash 3.2 (no `wait -n`), so a lightweight `kill -0` loop exits as soon as either `advertise` or `tunnel_relay.py` stops, letting `launchd` cleanly restart both together.
---

## Files (`assets/`)

All scripts and templates live under `assets/` beside this `SKILL.md` so day-to-day deploys stay lightweight and files can be copied directly:

| Asset | Destination | Purpose |
|---|---|---|
| [`assets/advertise.c`](assets/advertise.c) | `~/.local/share/iphone-tailnet/advertise.c` | Single-interface mDNS `_remotepairing._tcp` + `.local` A-record advertiser |
| [`assets/tunnel_relay.py`](assets/tunnel_relay.py) | `~/.local/share/iphone-tailnet/tunnel_relay.py` | Local-peer-filtered TCP relay tracking dynamic tunnel ports via `remotepairingd` log |
| [`assets/relay.sh`](assets/relay.sh) | `~/.local/share/iphone-tailnet/relay.sh` | Compiles `advertise.c` if needed and supervises both processes for `launchd` |
| [`assets/device.env.example`](assets/device.env.example) | `~/.config/iphone-tailnet/device.env` (`chmod 600`) | Per-phone Tailscale IP, generic `.local` hostname, pairing port, and TXT record |
| [`assets/local.iphone-tailnet.plist.example`](assets/local.iphone-tailnet.plist.example) | `~/Library/LaunchAgents/local.iphone-tailnet.plist` | LaunchAgent template (replace `/Users/YOU` with `$HOME`) |
| [`assets/deploy.sh`](assets/deploy.sh) | `<project>/scripts/deploy.sh` | Per-project Release build, retry-aware install, and launch helper |
