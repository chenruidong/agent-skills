#!/usr/bin/env python3
"""Read-only, fail-closed diagnostics for this host's registered web services.

Run with python3 -I and the installed absolute script path. No shell execution,
caller-supplied programs, config paths, headers, credentials, or file writes.
"""
import argparse
import hashlib
import http.client
import ipaddress
import json
from pathlib import Path
import re
import socket
import ssl
import subprocess
import sys
import time
from urllib.parse import urlsplit

SAFE_PATHS = frozenset(("/", "/health", "/healthz", "/readyz", "/favicon.ico", "/robots.txt"))
LOOPBACK = frozenset(("127.0.0.1", "::1", "localhost"))
LIMIT = 32768
TIMEOUT = 8


class Refused(ValueError):
    pass


def port_number(value):
    if isinstance(value, bool):
        raise Refused("invalid port")
    try:
        port = int(value)
    except (TypeError, ValueError):
        raise Refused("invalid port")
    if not 1 <= port <= 65535 or str(port) != str(value):
        raise Refused("invalid port")
    return port


def read_registry():
    path = Path.home() / ".config/apps-dashboard/registry.json"
    if not path.exists():
        return {}
    if path.stat().st_size > 1024 * 1024:
        raise Refused("registry too large")
    data = json.loads(path.read_text(encoding="utf-8"))
    return data.get("apps", {})


def run_fixed(argv):
    # Do not inherit proxy, Python, Tailscale socket, or loader overrides.
    env = {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin:/usr/local/bin:/opt/homebrew/bin",
           "HOME": str(Path.home()), "LANG": "en_US.UTF-8"}
    result = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True,
                            text=True, timeout=TIMEOUT, env=env, check=False)
    if result.returncode:
        raise Refused("diagnostic command failed: " + " ".join(argv[:3]))
    if len(result.stdout) > 2 * 1024 * 1024:
        raise Refused("diagnostic output too large")
    return result.stdout


def tailscale_json(args):
    candidates = ("/usr/local/bin/tailscale", "/opt/homebrew/bin/tailscale",
                  "/Applications/Tailscale.app/Contents/MacOS/Tailscale",
                  "/usr/bin/tailscale")
    for path in candidates:
        if Path(path).is_file():
            return json.loads(run_fixed([path] + args))
    raise Refused("Tailscale CLI not found")


def parse_url(url):
    # Canonical literal paths only: no encoded routes, backslashes, control chars,
    # credentials, queries (including empty ?), fragments, or authority tricks.
    if not url.isascii() or any(ord(c) <= 32 or ord(c) == 127 for c in url):
        raise Refused("URL must be printable ASCII without whitespace")
    if any(c in url for c in ("%", "\\", "?", "#", "@")):
        raise Refused("credentials, encoded paths, queries and fragments are not allowed")
    parsed = urlsplit(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise Refused("only absolute HTTP(S) URLs are allowed")
    host = parsed.hostname.lower()
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    path = parsed.path or "/"
    if path not in SAFE_PATHS:
        raise Refused("path is outside the helper's fixed read-only probe scope")
    return parsed.scheme, host, port, path


def proxy_port(value):
    if not isinstance(value, str):
        return None
    try:
        scheme, host, port, path = parse_url(value)
        if scheme == "http" and host in LOOPBACK and path == "/":
            return port
    except ValueError:
        pass
    return None


def inventory(registry, status, serve):
    own = status.get("Self") or {}
    dns = (own.get("DNSName") or "").lower().rstrip(".")
    ips = {str(ipaddress.ip_address(ip)) for ip in own.get("TailscaleIPs", [])}
    local_ports, apps, routes = set(), {}, {}
    for name, app in registry.items():
        # Remote dashboard entries have URL instead of a local port. Never probe them.
        if not isinstance(app, dict) or app.get("url") or not app.get("port"):
            continue
        port = port_number(app["port"])
        local_ports.add(port)
        if app.get("via"):
            local_ports.add(port_number(app["via"]))
        apps[name] = {key: app[key] for key in ("port", "https_port", "via", "repo", "launchd") if key in app}
    for hostport, web in (serve.get("Web") or {}).items():
        authority = urlsplit("https://" + hostport)
        if not dns or authority.hostname != dns:
            continue
        port = authority.port or 443
        routes[port] = {}
        for mount, handler in (web.get("Handlers") or {}).items():
            backend = proxy_port(handler.get("Proxy"))
            routes[port][mount] = backend
            if backend:
                local_ports.add(backend)
    return {"dns": dns, "ips": sorted(ips), "ports": sorted(local_ports),
            "apps": apps, "routes": routes}


def discover():
    status, serve, warnings = {}, {}, []
    for args, destination in ((["status", "--json"], status),
                              (["serve", "status", "--json"], serve)):
        try:
            destination.update(tailscale_json(args))
        except (OSError, ValueError, subprocess.SubprocessError):
            warnings.append("Cannot read tailscale " + " ".join(args) + "; tailnet evidence may be unavailable")
    data = inventory(read_registry(), status, serve)
    data["warnings"] = warnings
    return data


def destination(url, data, resolver=socket.getaddrinfo):
    scheme, host, port, path = parse_url(url)
    if host in LOOPBACK:
        if port not in data["ports"]:
            raise Refused("loopback port is not a discovered local web service")
        return scheme, host, port, path, "::1" if host == "::1" else "127.0.0.1"
    if not data["dns"] or host != data["dns"] or scheme != "https":
        raise Refused("tailnet URL is not this host's verified HTTPS Serve name")
    handlers = data["routes"].get(port, {})
    mounts = [mount for mount in handlers if path == mount or path.startswith(mount.rstrip("/") + "/")]
    if not mounts or not handlers[max(mounts, key=len)]:
        raise Refused("Serve path does not map to a verified loopback HTTP backend")
    resolved = {str(ipaddress.ip_address(row[4][0])) for row in resolver(host, port, type=socket.SOCK_STREAM)}
    if not resolved or not resolved.issubset(set(data["ips"])):
        raise Refused("DNS does not resolve exclusively to this machine's Tailscale Self IPs")
    # Pin the verified address; do not perform a second DNS lookup at connect time.
    address = sorted(resolved, key=lambda ip: (":" in ip, ip))[0]
    return scheme, host, port, path, address


def redact(text):
    text = re.sub(r'(?i)((?:token|password|secret|api[_-]?key|authorization)[\s"\x27:=]+)[^\s"\x27<>;,]+', r'\1[redacted]', text)
    text = re.sub(r'(?i)(https?://[^\s"\x27<>?#]+)[?#][^\s"\x27<>]*', r'\1?[redacted]', text)
    return "".join(c if c in "\n\t" or ord(c) >= 32 and ord(c) != 127 else "?" for c in text)


def probe(url, data, method="GET", body=False):
    scheme, host, port, path, address = destination(url, data)
    if method not in ("GET", "HEAD"):
        raise Refused("only GET and HEAD are allowed")
    if scheme == "https":
        conn = http.client.HTTPSConnection(host, port, timeout=TIMEOUT, context=ssl.create_default_context())
    else:
        conn = http.client.HTTPConnection(host, port, timeout=TIMEOUT)
    conn._create_connection = lambda ignored, timeout, source_address=None: socket.create_connection((address, port), timeout, source_address)
    start = time.monotonic()
    try:
        conn.request(method, path, headers={"Accept-Encoding": "identity", "User-Agent": "local-app-troubleshoot/1"})
        response = conn.getresponse()
        raw = b""
        while method == "GET" and len(raw) <= LIMIT:
            remaining = TIMEOUT - (time.monotonic() - start)
            if remaining <= 0:
                raise TimeoutError("probe exceeded total response time budget")
            # read1 returns after at most one underlying read. Reset its timeout
            # to the remaining budget so a slow stream cannot extend it forever.
            if conn.sock:
                conn.sock.settimeout(remaining)
            chunk = response.read1(min(8192, LIMIT + 1 - len(raw)))
            if not chunk:
                break
            raw += chunk
        result = {"url": url, "method": method, "connected_ip": address, "status": response.status,
                  "seconds": round(time.monotonic() - start, 3), "bytes_sampled": min(len(raw), LIMIT),
                  "truncated": len(raw) > LIMIT, "sha256_sample": hashlib.sha256(raw[:LIMIT]).hexdigest(),
                  "headers": {key: redact(value) for key, value in response.getheaders()
                              if key.lower() in ("content-type", "content-length", "location", "cache-control", "content-security-policy")}}
        if body:
            result["body_sample"] = redact(raw[:8192].decode("utf-8", errors="replace"))
        return result
    finally:
        conn.close()


def listeners(port, data):
    if port not in data["ports"]:
        raise Refused("port is not a discovered local web service")
    binary = next((p for p in ("/usr/sbin/lsof", "/usr/bin/lsof") if Path(p).is_file()), None)
    if not binary:
        raise Refused("lsof not installed; inspect the listener with existing platform tools")
    # lsof exit 1 means no matching listener, a useful diagnostic result.
    try:
        output = run_fixed([binary, "-nP", "-a", "-iTCP:" + str(port), "-sTCP:LISTEN", "-Fpcn"])
    except Refused:
        output = "No listener found, or lsof could not inspect it."
    return {"port": port, "listeners": redact(output[:16384])}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    subs = parser.add_subparsers(dest="command", required=True)
    subs.add_parser("discover", allow_abbrev=False)
    p = subs.add_parser("probe", allow_abbrev=False)
    p.add_argument("url")
    p.add_argument("--method", choices=("GET", "HEAD"), default="GET")
    p.add_argument("--body", action="store_true", help="include a redacted 8 KiB response sample")
    p = subs.add_parser("listeners", allow_abbrev=False)
    p.add_argument("port", type=port_number)
    args = parser.parse_args(argv)
    try:
        data = discover()
        result = data if args.command == "discover" else (listeners(args.port, data) if args.command == "listeners" else probe(args.url, data, args.method, args.body))
        print(json.dumps(result, indent=2, ensure_ascii=True))
        return 0 if args.command != "probe" or result["status"] < 400 else 1
    except (OSError, ValueError, http.client.HTTPException, subprocess.SubprocessError) as exc:
        print(json.dumps({"error": redact(str(exc)), "kind": type(exc).__name__}), file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
