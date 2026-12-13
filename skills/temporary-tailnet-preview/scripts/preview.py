#!/usr/bin/env python3
"""One-file, deadline-enforced, foreground Tailscale preview."""
import argparse
import datetime as dt
import http.server
import json
import os
import random
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path


def command(*args):
    return subprocess.run(['tailscale', *args], capture_output=True, text=True, timeout=10, check=True)


def config(kind):
    out = command(kind, 'status', '--json').stdout.strip()
    return json.loads(out or '{}')


def config_layers(conf):
    yield conf
    for child in conf.get('Foreground', {}).values():
        if isinstance(child, dict):
            yield from config_layers(child)


def free_port():
    occupied = set()
    for kind in ('serve', 'funnel'):
        for layer in config_layers(config(kind)):
            occupied.update(layer.get('TCP', {}))
    for port in random.sample(range(20000, 60000), 100):
        if str(port) in occupied:
            continue
        with socket.socket() as s:
            try:
                s.bind(('127.0.0.1', port))
                return port
            except OSError:
                pass
    raise RuntimeError('No unused preview port found')


def own_mapping(conf, port, local_port):
    target = f'http://127.0.0.1:{local_port}'
    for layer in config_layers(conf):
        tcp = layer.get('TCP', {}).get(str(port), {})
        if tcp.get('HTTPS') and any(
            k.endswith(':'+str(port)) and v.get('Handlers', {}).get('/', {}).get('Proxy', '').rstrip('/') == target
            for k, v in layer.get('Web', {}).items()):
            return True
    return False


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('html', type=Path)
    p.add_argument('--minutes', type=int, default=1440, choices=range(1, 1441), metavar='1..1440', help='Preview lifetime in minutes (default: 1440 / one day)')
    args = p.parse_args()
    source = args.html.resolve(strict=True)
    if not source.is_file() or source.suffix.lower() not in ('.html', '.htm'):
        raise ValueError('Provide one existing HTML file')
    content = source.read_bytes()
    if len(content) > 20_000_000:
        raise ValueError('HTML file exceeds 20 MB')
    deadline = time.time() + args.minutes * 60
    port = free_port()
    info = json.loads(command('status', '--json').stdout)
    host = info.get('Self', {}).get('DNSName', '').rstrip('.')
    if not host or info.get('BackendState') != 'Running':
        raise RuntimeError('Tailscale is not running or has no MagicDNS name')
    stop = threading.Event()
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self): self.respond(False)
        def do_HEAD(self): self.respond(True)
        def respond(self, head):
            if time.time() >= deadline:
                self.send_error(410, 'Preview expired'); stop.set(); return
            if self.path.split('?', 1)[0] not in ('/', '/index.html'):
                self.send_error(404); return
            self.send_response(200)
            self.send_header('Content-Type', 'text/html; charset=utf-8')
            self.send_header('Content-Length', str(len(content)))
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.end_headers()
            if not head: self.wfile.write(content)
        def log_message(self, *args): pass
    server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    server.daemon_threads = True
    server.timeout = 0.25
    local_port = server.server_address[1]
    child = None
    def interrupt(_signum, _frame): stop.set()
    signal.signal(signal.SIGINT, interrupt)
    signal.signal(signal.SIGTERM, interrupt)
    try:
        child = subprocess.Popen(['tailscale', 'serve', '--https='+str(port), 'http://127.0.0.1:'+str(local_port)], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        ready_by = time.monotonic() + 12
        while time.monotonic() < ready_by and not stop.is_set():
            if child.poll() is not None:
                raise RuntimeError('Tailscale Serve exited: '+child.stderr.read().strip())
            if own_mapping(config('serve'), port, local_port): break
            time.sleep(.2)
        else:
            raise RuntimeError('Preview mapping was not confirmed')
        expiry = dt.datetime.fromtimestamp(deadline, dt.timezone.utc).isoformat(timespec='seconds')
        print(f'URL: https://{host}:{port}/\nExpires: {expiry}\nSupervisor PID: {os.getpid()}\nSource: {source}', flush=True)
        while not stop.is_set() and time.time() < deadline and child.poll() is None:
            server.handle_request()
        if child.poll() is not None and not stop.is_set() and time.time() < deadline:
            print('ERROR: Tailscale Serve exited unexpectedly', file=sys.stderr)
            return 1
        return 0
    finally:
        server.server_close()
        if child is not None and child.poll() is None:
            child.send_signal(signal.SIGINT)
            try: child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                child.terminate()
                try: child.wait(timeout=3)
                except subprocess.TimeoutExpired: child.kill(); child.wait()
        try:
            if own_mapping(config('serve'), port, local_port):
                print(f'WARNING: preview mapping on port {port} remains; inspect and remove only if still owned by this preview.', file=sys.stderr)
            else:
                print(f'Preview stopped; its mapping on port {port} is no longer present as the preview target.', file=sys.stderr)
        except Exception as exc:
            print(f'WARNING: unable to verify cleanup on port {port}: {exc}', file=sys.stderr)


if __name__ == '__main__':
    try: sys.exit(main())
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError, json.JSONDecodeError) as exc:
        print(f'Preview failed: {exc}', file=sys.stderr)
        sys.exit(1)
