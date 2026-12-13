import importlib.util
import json
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = Path(__file__).resolve().parents[1] / "scripts/local_probe.py"
spec = importlib.util.spec_from_file_location("local_probe", SCRIPT)
probe = importlib.util.module_from_spec(spec)
spec.loader.exec_module(probe)


def fixture(port=8798):
    return probe.inventory(
        {"local": {"port": port}, "peer": {"url": "https://other.ts.net/", "port": 9000}},
        {"Self": {"DNSName": "self.example.ts.net.", "TailscaleIPs": ["100.64.0.1"]}},
        {"Web": {"self.example.ts.net:8443": {"Handlers": {
            "/": {"Proxy": "http://127.0.0.1:" + str(port)},
            "/healthz": {"Proxy": "http://other.ts.net:9000"}}},
            "other.ts.net:9000": {"Handlers": {"/": {"Proxy": "http://127.0.0.1:9000"}}}}})


def resolve(ip):
    return lambda *args, **kwargs: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 8443))]


class BoundaryTests(unittest.TestCase):
    def test_local_target_and_own_alias(self):
        data = fixture()
        self.assertEqual(probe.destination("http://localhost:8798/health", data)[-1], "127.0.0.1")
        self.assertEqual(probe.destination("https://self.example.ts.net:8443/", data, resolve("100.64.0.1"))[-1], "100.64.0.1")
        self.assertNotIn(9000, data["ports"])

    def test_scope_escape_is_refused(self):
        data = fixture()
        urls = ["https://other.ts.net:8443/", "https://example.org/", "http://127.0.0.1:22/",
                "https://self.example.ts.net:9000/", "http://self.example.ts.net:8443/",
                "https://100.64.0.2/", "https://100.64.0.1:8443/", "file:///etc/passwd",
                "http://127.0.0.1:8798/reset", "http://127.0.0.1:8798/?token=secret",
                "http://user:pass@localhost:8798/", "http://127.0.0.1:8798/%2e%2e/",
                "http://127.0.0.1:8798/\\evil", "http://127.0.0.1:8798/#a",
                "http://127.0.0.1:8798/?", "http://127.0.0.1:8798/\n"]
        for url in urls:
            with self.subTest(url=url), self.assertRaises(ValueError):
                probe.destination(url, data, resolve("100.64.0.1"))

    def test_dns_rebinding_and_shadow_handler(self):
        data = fixture()
        with self.assertRaises(probe.Refused):
            probe.destination("https://self.example.ts.net:8443/", data, resolve("203.0.113.1"))
        with self.assertRaises(probe.Refused):
            probe.destination("https://self.example.ts.net:8443/healthz", data, resolve("100.64.0.1"))
        with self.assertRaises(probe.Refused):
            probe.destination("https://self.example.ts.net:8443/", fixture_without_self(), resolve("100.64.0.1"))

    def test_untrusted_proxy_shapes(self):
        for value in ("http://localhost:8798/?token=x", "http://evil:8798", "https://127.0.0.1:8798", "file:///x", "http://127.0.0.1:8798/app"):
            self.assertIsNone(probe.proxy_port(value))

    def test_no_write_or_arbitrary_flags(self):
        for argv in (["probe", "http://localhost/", "--method", "POST"],
                     ["probe", "http://localhost/", "--output", "/tmp/x"],
                     ["discover", "--config", "/tmp/x"], ["restart", "local"]):
            with self.assertRaises(SystemExit), patch("sys.stderr"):
                probe.main(argv)


def fixture_without_self():
    return probe.inventory({"local": {"port": 8798}}, {}, {})


class HTTPTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.requests = []
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                cls.requests.append(self.path)
                if self.path == "/health":
                    self.send_response(302)
                    self.send_header("Location", "https://other.ts.net/?token=secret")
                    self.end_headers()
                else:
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html")
                    self.send_header("Set-Cookie", "session=secret")
                    self.end_headers()
                    try:
                        self.wfile.write(b'token=secret\n' + b'x' * 70000)
                    except (BrokenPipeError, ConnectionResetError):
                        pass
            def do_HEAD(self):
                cls.requests.append("HEAD " + self.path)
                self.send_response(200)
                self.end_headers()
            def log_message(self, *args):
                pass
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.data = fixture(cls.server.server_port)
        cls.base = "http://127.0.0.1:" + str(cls.server.server_port)

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join()

    def test_real_http_bounds_and_redaction(self):
        result = probe.probe(self.base + "/", self.data, body=True)
        self.assertEqual(result["status"], 200)
        self.assertTrue(result["truncated"])
        self.assertEqual(result["bytes_sampled"], probe.LIMIT)
        self.assertNotIn("secret", result["body_sample"])
        self.assertNotIn("Set-Cookie", result["headers"])
        self.assertEqual(probe.probe(self.base + "/", self.data, method="HEAD")["bytes_sampled"], 0)

    def test_redirect_not_followed(self):
        before = len(self.requests)
        result = probe.probe(self.base + "/health", self.data)
        self.assertEqual(result["status"], 302)
        self.assertNotIn("secret", result["headers"]["Location"])
        self.assertEqual(len(self.requests), before + 1)


class InstallerTests(unittest.TestCase):
    def test_preservation_idempotence_and_copy_requirement(self):
        import os
        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp)
            (home / ".claude").mkdir()
            (home / ".codex").mkdir()
            old = {"permissions": {"allow": ["Bash(git status *)"], "deny": ["Bash(rm *)"]},
                   "sandbox": {"enabled": True, "network": {"allowedDomains": ["example.org"]}},
                   "hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "cluster_hook.py"}]}]}}
            settings = home / ".claude/settings.json"
            settings.write_text(json.dumps(old))
            for path in (home / ".claude/CLAUDE.md", home / ".codex/AGENTS.md"):
                path.write_text("Existing rules\n")
            env = dict(os.environ, KIT_HOME=temp, HOME=temp, PYTHONDONTWRITEBYTECODE="1")
            command = [sys.executable, str(ROOT / "kit.py"), "--apply", "--only", "local-app-troubleshoot"]
            result = subprocess.run(command, env=env, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            first = settings.read_bytes()
            changed = json.loads(first)
            self.assertEqual(changed["hooks"], old["hooks"])
            self.assertEqual(changed["sandbox"]["network"], old["sandbox"]["network"])
            self.assertTrue(changed["sandbox"]["enabled"])
            self.assertEqual(changed["permissions"]["deny"], old["permissions"]["deny"])
            self.assertIn("Bash(git status *)", changed["permissions"]["allow"])
            self.assertNotIn("Bash(python3 *)", changed["permissions"]["allow"])
            self.assertTrue(all("-I" in entry and "local_probe.py" in entry for entry in changed["sandbox"]["excludedCommands"]))
            self.assertFalse((home / ".agents/skills/local-app-troubleshoot").is_symlink())
            second = subprocess.run(command, env=env, capture_output=True, text=True)
            self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
            self.assertEqual(first, settings.read_bytes())
            refused = subprocess.run(command + ["--link"], env=env, capture_output=True, text=True)
            self.assertNotEqual(refused.returncode, 0)
            self.assertFalse((home / ".agents/skills/local-app-troubleshoot").is_symlink())
            for path in (home / ".claude/CLAUDE.md", home / ".codex/AGENTS.md"):
                text = path.read_text()
                self.assertTrue(text.startswith("Existing rules\n"))
                self.assertEqual(text.count("<!-- local-app-troubleshoot:begin"), 1)
            # Antigravity: Priority-3 symlink to copied install + rule-only plugin (NO hooks, NO config.json)
            agy_link = home / ".gemini/config/skills/local-app-troubleshoot"
            self.assertTrue(agy_link.is_symlink())
            self.assertEqual(agy_link.resolve(), (home / ".agents/skills/local-app-troubleshoot").resolve())
            agy_plugin = home / ".gemini/config/plugins/local-app-troubleshoot"
            self.assertTrue((agy_plugin / "plugin.json").is_file())
            agy_rule = (agy_plugin / "rules/AGENTS.md").read_text(encoding="utf-8")
            self.assertIn("Antigravity", agy_rule)
            self.assertFalse((agy_plugin / "hooks.json").exists())
            self.assertFalse((home / ".gemini/config/config.json").exists())


if __name__ == "__main__":
    unittest.main()
