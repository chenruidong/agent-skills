import importlib.util
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


daily_log = load("daily_log_under_test", ROOT / "scripts" / "daily_log.py")
thread_script = ROOT.parent / "thread-handoff" / "scripts" / "thread.py"
if not thread_script.exists():  # staging layout used while developing this fix
    thread_script = ROOT / "scripts" / "thread.py"
thread = load("thread_under_test", thread_script)


class ProgressFormatTests(unittest.TestCase):
    def parse(self, body: str):
        with tempfile.TemporaryDirectory() as tmp:
            progress = Path(tmp) / "thread" / "progress.md"
            progress.parent.mkdir()
            progress.write_text(body, encoding="utf-8")
            return daily_log.parse_progress(progress)

    def test_codex_bullets_remain_bullets_and_helper_metadata_is_removed(self):
        result = self.parse(
            """# Progress — Example

## Current state
- Updated: 2026-09-17 12:00 EDT · codex · mini
- Working on: parser
- Next action: test it
- Blockers: none

## Log

### 2026-09-17 12:00 EDT · codex · mini · `main`@`abc1234`
- Updated: 2026-09-17 12:00 EDT · codex · mini
- Repo state: `main` @ `abc1234` · uncommitted: none
- Implemented the parser.
- Verified it
  on wrapped text.
"""
        )
        self.assertEqual(
            result["entries"][0]["bullets"],
            ["Implemented the parser.", "Verified it on wrapped text."],
        )

    def test_claude_prose_tables_and_lists_are_normalized_without_data_loss(self):
        result = self.parse(
            """# Progress — Example

## Current state
- Updated: 2026-09-17 17:10 EDT · claude-code · MBP
- Working on: a long value that
  wraps onto another line.
- Next action, in order:
  1. Run the test.
  2. Render the page.
- Blockers: none

## Log

### 2026-09-17 17:10 EDT · claude-code · MBP · `main`@`abc1234`

**Done.** Wrote a prose-style entry
that wraps across lines.

| item | result |
|---|---|
| parser | fixed |

- Explicit list item
  with a continuation.
- Measured epoch 1789659958 ->
  1789660293) = 240.3 Mbit/s.
"""
        )
        self.assertEqual(result["current"]["working on"], "a long value that wraps onto another line.")
        self.assertEqual(
            result["current"]["next action"],
            "1. Run the test. 2. Render the page.",
        )
        self.assertEqual(
            result["entries"][0]["bullets"],
            [
                "**Done.** Wrote a prose-style entry that wraps across lines.",
                "| item | result | |---|---| | parser | fixed |",
                "Explicit list item with a continuation.",
                "Measured epoch 1789659958 -> 1789660293) = 240.3 Mbit/s.",
            ],
        )

    def test_noncanonical_dated_stamp_is_kept_on_its_day_with_unknown_time(self):
        result = self.parse(
            """# Progress — Example
## Current state
- Updated: 2026-09-08 · claude-code · MBP
## Log
### 2026-09-08 (later same day) · claude-code · MBP · `main`@`abc1234`
- Finished follow-up.
"""
        )
        entry = result["entries"][0]
        self.assertEqual(entry["date"], "2026-09-08")
        self.assertEqual(entry["time"], "")
        self.assertEqual(entry["agent"], "claude-code")
        self.assertIn("later same day", entry["extra"])

    def test_thread_list_reader_accepts_wrapped_and_ordered_next_action(self):
        # thread.py list = summarize(Thread.view()); daily_log reads v2 threads through the same view.
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "2026-09-17-mbp-example"
            folder.mkdir()
            (folder / "progress.md").write_text(  # frozen v1 history, read in place
                """# Progress — Example
## Current state
- Updated: 2026-09-17 17:10 EDT · claude-code · MBP
- Working on: parser
  normalization.
- Next action, in order:
  1. Test.
  2. Render.
- Blockers: none
## Log
""",
                encoding="utf-8",
            )
            legacy = thread.summarize(thread.ts.Thread(folder).view())
            self.assertEqual(legacy["working"], "parser normalization.")
            self.assertEqual(legacy["next"], "1. Test. 2. Render.")

            body = thread.normalize_log(
                """### 2026-09-18 09:00 EDT · codex · mini · `main`@`abc1234`
- Rendered the page.

## Current state
- Working on: page
  rendering.
- Next action, in order:
  1. Narrate.
  2. Publish.
""",
                "codex",
            )
            thread.ts.Thread(folder).write_entry("log", body, "mini", "codex")
            latest = thread.summarize(thread.ts.Thread(folder).view())
            record = daily_log.thread_record(folder)
        self.assertEqual(latest["working"], "page rendering.")
        self.assertEqual(latest["next"], "1. Narrate. 2. Publish.")
        self.assertEqual(record["format"], 2)
        self.assertEqual(record["current"]["next action"], "1. Narrate. 2. Publish.")
        self.assertEqual([e["bullets"] for e in record["entries"]], [["Rendered the page."]])

    def test_render_marks_an_existing_narrative_when_source_notes_changed(self):
        view = {
            "date": "2026-09-17",
            "repos": [],
            "timeline": [],
            "stats": {"repos": 0, "threads": 0, "entries": 0, "agents": {}, "machines": {}, "first": "", "last": ""},
        }
        rendered = daily_log.render_day(
            view,
            None,
            None,
            ({"hash": "old", "narrator": "codex", "generated": "earlier", "machine": "mini"}, "Summary."),
            {"timeline": True, "narrate_hour": 22},
        )
        self.assertIn("source notes changed since this summary", rendered)


if __name__ == "__main__":
    unittest.main()
