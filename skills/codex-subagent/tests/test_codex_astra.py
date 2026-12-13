"""Offline unit tests for codex_astra.py (zero Codex quota required)."""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "codex_astra.py"
SPEC = importlib.util.spec_from_file_location("codex_astra", SCRIPT)
assert SPEC and SPEC.loader
MOD = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MOD)


class TestCodexAstra(unittest.TestCase):
    def test_validate_label(self):
        self.assertEqual(MOD.validate_label("proj-main_01.a"), "proj-main_01.a")
        for bad in ("", "../escape", "has space", "-starts-dash", "a/b"):
            with self.assertRaises(SystemExit):
                MOD.validate_label(bad)

    def test_classify_limits_tiers(self):
        now = 1_700_000_000.0
        green = MOD.classify_limits(
            {
                "rateLimits": {
                    "planType": "prolite",
                    "primary": {"windowDurationMins": 300, "usedPercent": 10, "resetsAt": now + 3600},
                    "secondary": {"windowDurationMins": 10080, "usedPercent": 20, "resetsAt": now + 4 * 86400},
                }
            },
            None,
            now=now,
        )
        self.assertEqual(green["tier"], "GREEN")

        amber = MOD.classify_limits(
            {
                "rateLimits": {
                    "primary": {"windowDurationMins": 300, "usedPercent": 75, "resetsAt": now + 3600},
                }
            },
            None,
            now=now,
        )
        self.assertEqual(amber["tier"], "AMBER")

        red = MOD.classify_limits(
            {
                "rateLimits": {
                    "secondary": {"windowDurationMins": 10080, "usedPercent": 96, "resetsAt": now + 3600},
                }
            },
            None,
            now=now,
        )
        self.assertEqual(red["tier"], "RED")

        unknown = MOD.classify_limits(None, "codex CLI not on PATH", now=now)
        self.assertEqual(unknown["tier"], "UNKNOWN")

    def test_parse_events(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "events.jsonl"
            p.write_text(
                "\n".join(
                    [
                        json.dumps({"type": "thread.started", "thread_id": "01a22709-c39f-7e70-8246-7bc5d624449f"}),
                        "not json",
                        json.dumps({"type": "turn.completed", "usage": {"input_tokens": 100, "output_tokens": 20}}),
                        json.dumps({"type": "turn.completed", "usage": {"input_tokens": 50, "output_tokens": 5}}),
                        json.dumps({"type": "error", "message": "oops"}),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            tid, usage, errs = MOD.parse_events(p)
            self.assertEqual(tid, "01a22709-c39f-7e70-8246-7bc5d624449f")
            self.assertEqual(usage, {"input_tokens": 150, "output_tokens": 25})
            self.assertEqual(errs, 1)

    def test_cli_status_read_delete_with_isolated_home(self):
        with tempfile.TemporaryDirectory() as td:
            env = dict(os.environ, CODEX_ASTRA_HOME=td)
            tdir = Path(td) / "threads" / "demo-main"
            tdir.mkdir(parents=True)
            reply = tdir / "turn-01.md"
            reply.write_text("hello from astra\n", encoding="utf-8")
            (tdir / "meta.json").write_text(
                json.dumps(
                    {
                        "label": "demo-main",
                        "role": "main",
                        "model": "gpt-6.3-astra",
                        "effort": "high",
                        "workdir": td,
                        "sandbox": "read-only",
                        "thread_id": "01a22709-c39f-7e70-8246-7bc5d624449f",
                        "turns": [{"turn": 1, "action": "run", "exit": 0, "wall_s": 3, "reply": str(reply)}],
                    }
                ),
                encoding="utf-8",
            )
            r_status = subprocess.run([sys.executable, str(SCRIPT), "status", "--json"], env=env, capture_output=True, text=True, check=True)
            rows = json.loads(r_status.stdout)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["label"], "demo-main")

            r_read = subprocess.run([sys.executable, str(SCRIPT), "read", "demo-main"], env=env, capture_output=True, text=True, check=True)
            self.assertEqual(r_read.stdout, "hello from astra\n")

            subprocess.run([sys.executable, str(SCRIPT), "delete", "demo-main"], env=env, capture_output=True, text=True, check=True)
            self.assertFalse(tdir.exists())

    def test_subagent_env_disables_thread_handoff_only(self):
        env = MOD.build_subagent_env()
        self.assertEqual(env.get("THREAD_HANDOFF_DISABLE"), "1")
        self.assertNotIn("CLUSTER_JOBS_DISABLE", env)

    def test_defaults(self):
        self.assertEqual(MOD.DEFAULT_MODEL, "gpt-6.3-astra")
        self.assertIn("persistent", MOD.VALID_EFFORTS)


if __name__ == "__main__":
    unittest.main()
