"""Checks the installed apps-dashboard skill: its access rules and the appsd wrapper.

Run by propagate on every host (``python -m unittest discover -s tests``). Standard library only,
Python 3.8+. Nothing here reads or changes the real dashboard, registry or LaunchAgents: appsd runs
with HOME pointed at a temporary folder.
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SKILL = Path(__file__).resolve().parents[1]
TEXT = (SKILL / "SKILL.md").read_text(encoding="utf-8")
APPSD = SKILL / "scripts" / "appsd.py"


def section(title):
    """The section's text with line breaks folded, so wrapping never matters."""
    start = TEXT.index("\n## " + title)
    end = TEXT.find("\n## ", start + 1)
    return " ".join(TEXT[start:end if end != -1 else len(TEXT)].split())


class SkillText(unittest.TestCase):
    def test_frontmatter(self):
        head = TEXT.split("---", 2)[1]
        self.assertIn("name: apps-dashboard", head)
        self.assertIn("description: ", head)

    def test_access_rules(self):
        access = section("Access")
        for phrase in ("Tailscale accounts", "only access control", "secret keys", "owner-only checks",
                       "127.0.0.1", "never Funnel", "0.0.0.0", "do not block it in the app"):
            self.assertIn(phrase, access)

    def test_publishing_adds_no_lock(self):
        publish = section("When you create or publish a site")
        self.assertIn("no key, token or owner check of its own", publish)
        self.assertNotIn("with the `Tailscale-User-Login` owner check", publish)

    def test_no_owner_only_exception(self):
        self.assertNotIn("unless that app requires it", " ".join(TEXT.split()))


class Appsd(unittest.TestCase):
    def appsd(self, home, *args, repo=None):
        env = {k: v for k, v in os.environ.items() if k != "APPS_DASHBOARD_REPO"}
        env.update(HOME=home, USERPROFILE=home)
        if repo:
            env["APPS_DASHBOARD_REPO"] = repo
        return subprocess.run([sys.executable, str(APPSD)] + list(args), env=env,
                              capture_output=True, text=True, timeout=60)

    def test_not_installed_exits_3(self):
        with tempfile.TemporaryDirectory() as home:
            result = self.appsd(home, "scan")
        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertIn("not installed", result.stderr)

    def test_runs_the_checkout_cli(self):
        with tempfile.TemporaryDirectory() as home:
            package = Path(home) / "checkout" / "apps_dashboard"
            package.mkdir(parents=True)
            (package / "__init__.py").write_text("")
            (package / "__main__.py").write_text(
                "import json, os, sys\nprint(json.dumps([os.getcwd(), sys.argv[1:]]))\n")
            result = self.appsd(home, "check", "x", "--wait", "1", repo=str(package.parent))
            self.assertEqual(result.returncode, 0, result.stderr)
            cwd, args = json.loads(result.stdout)
            self.assertEqual(Path(cwd).resolve(), package.parent.resolve())
            self.assertEqual(args, ["check", "x", "--wait", "1"])


if __name__ == "__main__":
    unittest.main()
