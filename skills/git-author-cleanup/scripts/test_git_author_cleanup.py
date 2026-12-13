#!/usr/bin/env python3

from __future__ import annotations

import os
import re
import shlex
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import git_author_cleanup as cleanup


SCRIPT = Path(__file__).with_name("git_author_cleanup.py")
TARGET_TEXT = r"Claude|anthropic\.com"
TARGET = re.compile(TARGET_TEXT, re.IGNORECASE)
KEYS = cleanup.selected_keys([])


def run(
    args: list[str],
    *,
    cwd: Path | None = None,
    input_text: str | None = None,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    process = subprocess.run(
        args,
        cwd=cwd,
        input=input_text,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
        check=False,
    )
    if process.returncode != 0:
        raise AssertionError(
            f"command failed ({process.returncode}): {shlex.join(args)}\n"
            f"stdout:\n{process.stdout}\nstderr:\n{process.stderr}"
        )
    return process


class MessageTransformTests(unittest.TestCase):
    def transform(self, value: bytes) -> tuple[bytes, int]:
        return cleanup.transform_message(value, TARGET, KEYS)

    def test_removes_only_target_trailer_and_separator(self) -> None:
        original = b"Subject\n\nBody.\n\nCo-Authored-By: Claude Opus <noreply@anthropic.com>\n"
        rewritten, removed = self.transform(original)
        self.assertEqual(rewritten, b"Subject\n\nBody.\n")
        self.assertEqual(removed, 1)

    def test_preserves_human_and_unknown_trailers(self) -> None:
        original = (
            b"Subject\n\nBody.\n\n"
            b"Co-Authored-By: Human <human@example.com>\n"
            b"Co-Authored-By: Claude <noreply@anthropic.com>\n"
            b"Reviewed-By: Reviewer <reviewer@example.com>\n"
        )
        rewritten, removed = self.transform(original)
        self.assertEqual(
            rewritten,
            b"Subject\n\nBody.\n\n"
            b"Co-Authored-By: Human <human@example.com>\n"
            b"Reviewed-By: Reviewer <reviewer@example.com>\n",
        )
        self.assertEqual(removed, 1)

    def test_preserves_ordinary_prose(self) -> None:
        original = b"Track CLAUDE.md\n\nClaude helped explain this file, but this is prose.\n"
        rewritten, removed = self.transform(original)
        self.assertEqual(rewritten, original)
        self.assertEqual(removed, 0)

    def test_preserves_nonfinal_attribution_like_line(self) -> None:
        original = (
            b"Subject\n\nCo-Authored-By: Claude <noreply@anthropic.com>\n\n"
            b"A final prose paragraph.\n"
        )
        rewritten, removed = self.transform(original)
        self.assertEqual(rewritten, original)
        self.assertEqual(removed, 0)

    def test_nondefault_key_requires_explicit_selection(self) -> None:
        original = b"Subject\n\nSigned-off-by: Claude <noreply@anthropic.com>\n"
        rewritten, removed = self.transform(original)
        self.assertEqual(rewritten, original)
        self.assertEqual(removed, 0)

        rewritten, removed = cleanup.transform_message(
            original, TARGET, cleanup.selected_keys(["signed-off-by"])
        )
        self.assertEqual(rewritten, b"Subject\n")
        self.assertEqual(removed, 1)

    def test_preserves_crlf_style(self) -> None:
        original = b"Subject\r\n\r\nBody.\r\n\r\nCo-Authored-By: Claude <noreply@anthropic.com>\r\n"
        rewritten, removed = self.transform(original)
        self.assertEqual(rewritten, b"Subject\r\n\r\nBody.\r\n")
        self.assertEqual(removed, 1)


class ThreadMapTests(unittest.TestCase):
    def test_records_map_and_classifies_thread_references(self) -> None:
        with tempfile.TemporaryDirectory(prefix="git-author-cleanup-threads-") as root_text:
            repo = Path(root_text) / "repo"
            thread = repo / ".threads" / "2026-01-01-example"
            thread.mkdir(parents=True)
            old = "a" * 40
            new = "b" * 40
            unchanged = "c" * 40
            source_map = Path(root_text) / "source.tsv"
            source_map.write_text(f"{old}\t{new}\n{unchanged}\t{unchanged}\n")
            (thread / "plan.md").write_text(
                "# Plan\n\n| Status | active |\n\n"
                f"Current instruction uses `{old[:7]}`.\n"
            )
            (thread / "progress.md").write_text(
                f"# Progress\n\n## Current state\n- Repo state: `{old[:8]}`\n\n"
                f"## Log\n\n### Earlier\n- Historical state: `{old}`\n"
            )

            recorded = run(
                [
                    sys.executable,
                    str(SCRIPT),
                    "record-map",
                    "--repo",
                    str(repo),
                    "--map",
                    str(source_map),
                    "--label",
                    "2026-01-01-example",
                    "--reason",
                    "test rewrite",
                    "--created-at",
                    "2026-01-01T00:00:00+00:00",
                ]
            )
            self.assertIn("RECORD_STATUS=created", recorded.stdout)
            record_path = repo / ".threads" / "history-rewrites" / "2026-01-01-example.tsv"
            self.assertEqual(cleanup.load_map(str(record_path)), {old: new, unchanged: unchanged})
            self.assertIn("# reason: test rewrite", record_path.read_text())

            repeated = run(
                [
                    sys.executable,
                    str(SCRIPT),
                    "record-map",
                    "--repo",
                    str(repo),
                    "--map",
                    str(source_map),
                    "--label",
                    "2026-01-01-example",
                ]
            )
            self.assertIn("RECORD_STATUS=already-present", repeated.stdout)

            scanned = run(
                [
                    sys.executable,
                    str(SCRIPT),
                    "scan-thread-refs",
                    "--repo",
                    str(repo),
                    "--map",
                    str(record_path),
                ]
            )
            self.assertIn("THREAD_REFERENCES=3", scanned.stdout)
            self.assertIn("PLAN_ACTIVE=1", scanned.stdout)
            self.assertIn("PROGRESS_LIVE=1", scanned.stdout)
            self.assertIn("PROGRESS_HISTORICAL_LOG=1", scanned.stdout)
            self.assertIn("AMBIGUOUS_PREFIXES=0", scanned.stdout)


class IntegrationTests(unittest.TestCase):
    def git(self, repo: Path, *args: str, input_text: str | None = None) -> str:
        return run(["git", "-C", str(repo), *args], input_text=input_text).stdout

    def commit(self, repo: Path, message: str, filename: str) -> None:
        (repo / filename).write_text(f"{filename}\n")
        self.git(repo, "add", filename)
        self.git(repo, "commit", "-F", "-", input_text=message)

    def test_full_branch_and_merge_rewrite_validates(self) -> None:
        with tempfile.TemporaryDirectory(prefix="git-author-cleanup-test-") as root_text:
            root = Path(root_text)
            source = root / "source"
            mirror = root / "rewrite.git"
            map_path = root / "map.tsv"

            run(["git", "init", "-b", "main", str(source)])
            self.git(source, "config", "user.name", "Human User")
            self.git(source, "config", "user.email", "human@example.com")
            self.commit(source, "root\n", "root.txt")
            self.commit(
                source,
                "target\n\nCo-Authored-By: Claude <noreply@anthropic.com>\n",
                "target.txt",
            )
            branch_point = self.git(source, "rev-parse", "HEAD").strip()

            self.git(source, "switch", "-c", "side")
            self.commit(
                source,
                "side\n\nCo-Authored-By: Claude <noreply@anthropic.com>\n",
                "side.txt",
            )

            self.git(source, "switch", "main")
            self.commit(
                source,
                "Track CLAUDE.md\n\nOrdinary Claude prose stays.\n\n"
                "Co-Authored-By: Human Two <human2@example.com>\n"
                "Co-Authored-By: Claude <noreply@anthropic.com>\n",
                "main.txt",
            )
            self.git(source, "merge", "--no-ff", "side", "-m", "merge side")
            self.assertEqual(branch_point, self.git(source, "merge-base", "main^2", "main~1").strip())

            run(
                [
                    "git",
                    "clone",
                    "--mirror",
                    "--no-local",
                    "--no-hardlinks",
                    str(source),
                    str(mirror),
                ]
            )

            message_filter = (
                f"{shlex.quote(sys.executable)} {shlex.quote(str(SCRIPT))} "
                f"filter-message --target-regex {shlex.quote(TARGET_TEXT)}"
            )
            commit_filter = (
                'new_commit=$(git commit-tree "$@") || exit $?; '
                f'printf "%s\\t%s\\n" "$GIT_COMMIT" "$new_commit" >> {shlex.quote(str(map_path))}; '
                'echo "$new_commit"'
            )
            filter_env = dict(os.environ)
            filter_env["FILTER_BRANCH_SQUELCH_WARNING"] = "1"
            run(
                [
                    "git",
                    f"--git-dir={mirror}",
                    "filter-branch",
                    "-f",
                    "--msg-filter",
                    message_filter,
                    "--commit-filter",
                    commit_filter,
                    "--",
                    "--branches",
                ],
                env=filter_env,
            )

            validation = run(
                [
                    sys.executable,
                    str(SCRIPT),
                    "validate-map",
                    "--git-dir",
                    str(mirror),
                    "--map",
                    str(map_path),
                    "--target-regex",
                    TARGET_TEXT,
                    "--verify-original-refs",
                    "--expect-message-changes",
                    "3",
                ]
            )
            self.assertIn("FAILURES=0", validation.stdout)
            self.assertIn("MESSAGE_CHANGES=3", validation.stdout)

            messages = run(
                ["git", f"--git-dir={mirror}", "log", "--branches", "--format=%B"]
            ).stdout
            self.assertNotRegex(messages, re.compile(r"Co-Authored-By: Claude", re.I))
            self.assertIn("Co-Authored-By: Human Two <human2@example.com>", messages)
            self.assertIn("Track CLAUDE.md", messages)
            self.assertIn("Ordinary Claude prose stays.", messages)


if __name__ == "__main__":
    unittest.main(verbosity=2)
