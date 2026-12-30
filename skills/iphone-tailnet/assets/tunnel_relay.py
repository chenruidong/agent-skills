#!/usr/bin/env python3
"""tunnel_relay.py: carry Xcode's connections to an iPhone across the tailnet.

remotepairingd connects to the address the phone advertises (here, this Mac's
LAN address, see advertise.c), first on the pairing port, then on a tunnel
port the phone opens for each connection. Many iPhones hand those out one after
another (64250, 64251, ...), so this keeps listeners open on the next WINDOW
ports after the last one it saw in remotepairingd's log, and moves the window
on as new ones appear. Each connection is forwarded byte for byte to the same
port on the phone's tailnet address; the tunnel itself stays end-to-end TLS.

Only connections originating from this Mac's own local IPv4 addresses are
forwarded; other hosts on the Mac's LAN are rejected immediately.

If the phone's counter has run past the window (after a long time away, say),
the first attempt fails, the log shows the new port, the window moves, and the
next attempt connects. deploy.sh retries once for that reason.

    tunnel_relay.py   # settings from $IPHONE_TAILNET_CONF or ~/.config/iphone-tailnet/device.env
"""

import asyncio
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

CONF = Path(os.environ.get("IPHONE_TAILNET_CONF", Path.home() / ".config/iphone-tailnet/device.env"))
STATE = CONF.with_name("last-tunnel-port")
WINDOW = 160
LOW, HIGH = 49152, 65535          # the phone's dynamic port range: the counter wraps from HIGH to LOW


def settings():
    env = {}
    for line in CONF.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            parts = shlex.split(v, comments=True)
            env[k.strip()] = parts[0] if parts else ""
    return env


def default_interface():
    out = subprocess.run(["/sbin/route", "-n", "get", "default"], capture_output=True, text=True).stdout
    m = re.search(r"interface:\s*(\S+)", out)
    if m and m.group(1).startswith("en"):
        return m.group(1)
    return "en0"


def bind_target(env):
    """Return (bind_ip, allowed_local_peer_ips) for the chosen LAN interface."""
    iface = (os.environ.get("BIND_IF") or env.get("BIND_IF") or "").strip() or default_interface()
    out = subprocess.run(["/sbin/ifconfig", iface], capture_output=True, text=True).stdout
    ips = re.findall(r"inet (\d+\.\d+\.\d+\.\d+)", out)
    ip = (os.environ.get("BIND_IP") or env.get("BIND_IP") or "").strip()
    if not ip:
        if not ips:
            sys.exit(f"{iface} has no IPv4 address")
        ip = ips[0]
    allowed = {ip, "127.0.0.1", *ips}
    return ip, allowed


def after(port, n):
    """The n ports after `port`, wrapping as the phone does."""
    span = HIGH - LOW + 1
    return [LOW + (port - LOW + i) % span for i in range(1, n + 1)]


class Relay:
    def __init__(self, local, phone, allowed_peers=None):
        self.local, self.phone = local, phone
        self.allowed_peers = set(allowed_peers) if allowed_peers is not None else {local, "127.0.0.1"}
        self.servers = {}          # port -> asyncio.Server

    async def pipe(self, reader, writer):
        try:
            while data := await reader.read(65536):
                writer.write(data)
                await writer.drain()
        except (ConnectionError, OSError):
            pass
        finally:
            try:
                writer.close()
            except Exception:
                pass

    def handler(self, port):
        async def handle(r1, w1):
            peer = w1.get_extra_info("peername")
            peer_ip = peer[0] if peer else None
            if peer_ip not in self.allowed_peers:
                print(f"port {port}: rejected non-local peer {peer_ip}", flush=True)
                w1.close()
                return
            try:
                r2, w2 = await asyncio.wait_for(asyncio.open_connection(self.phone, port), 15)
            except (OSError, asyncio.TimeoutError) as e:
                print(f"port {port}: phone unreachable ({e})", flush=True)
                w1.close()
                return
            print(f"port {port}: connected", flush=True)
            await asyncio.gather(self.pipe(r1, w2), self.pipe(r2, w1))
        return handle

    async def open(self, port):
        if port in self.servers:
            return
        try:
            self.servers[port] = await asyncio.start_server(self.handler(port), self.local, port, reuse_address=True)
        except OSError as e:          # in use on this Mac: skip it
            print(f"port {port}: can't listen ({e.strerror})", flush=True)

    async def keep(self, ports):
        """Listen on exactly `ports` (plus any connection still open on an old one)."""
        want = set(ports)
        for port in list(self.servers):
            if port not in want:
                self.servers.pop(port).close()
        for port in ports:
            await self.open(port)


async def follow_log(relay, fixed, start):
    await relay.keep(fixed + [start] + after(start, WINDOW))
    print(f"listening on {relay.local}: {', '.join(map(str, fixed))} and {start}+{WINDOW}", flush=True)
    proc = await asyncio.create_subprocess_exec(
        "/usr/bin/log", "stream", "--style", "compact", "--predicate",
        'process == "remotepairingd" AND eventMessage CONTAINS "Got tunnel endpoint"',
        stdout=asyncio.subprocess.PIPE)
    seen = re.compile(r"Got tunnel endpoint: '[^']*:(\d+)'")
    async for line in proc.stdout:
        m = seen.search(line.decode(errors="replace"))
        if m:
            port = int(m.group(1))
            STATE.write_text(str(port))
            print(f"tunnel asked for {port}", flush=True)
            # keep this one open too: it's the connection being made right now
            await relay.keep(fixed + [port] + after(port, WINDOW))
    sys.exit("log stream ended")


async def main():
    s = settings()
    local, allowed = bind_target(s)
    relay = Relay(local, s["PHONE_IP"], allowed_peers=allowed)
    saved = STATE.read_text().strip() if STATE.exists() else ""
    start = int(saved) if saved else int(s.get("TUNNEL_PORT_GUESS") or 64000)
    await follow_log(relay, [int(s["PAIR_PORT"])], start)


if __name__ == "__main__":
    asyncio.run(main())
