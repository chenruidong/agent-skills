"""Verbatim user-request logging (run: python3 -m unittest discover -s tests -v).

The prompt hook spools each user prompt host-locally; thread.py log/new/plan/status file them under
<thread>/requests/ exactly as typed. Prompts over ts.REQUEST_LIMIT characters wait for `thread.py summarize`.
Covers: exact round trip, the 20,000/20,001 boundary, order and duplicates, session isolation, nested runs,
idempotent retry, the Stop gate, Antigravity's field, missing fields, iCloud routing, show, pruning, path budget.
"""
import hashlib
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import unittest.mock
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCRIPTS = HERE.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))
import threadstore as ts  # noqa: E402

PY = sys.executable
SESSION_VARS = ("ANTIGRAVITY_CONVERSATION_ID", "CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID", "CODEX_SESSION_ID",
                "ANTIGRAVITY_AGENT", "CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_PROJECT_DIR", "THREAD_HANDOFF_DISABLE")
TRICKY = ("line one\r\nline two\rlone CR\n\n## Current state\n- working on: not a real state\n---\n"
          "### 2026-12-16 09:20 EST · claude-code · fake · `x`@`y`\n- not a bullet of the log\n"
          "中文 🙂 tab\tand $HOME `tick` \"dq\" 'sq' token sk-ant-api03-EXAMPLEONLY   \n\n")


def clean_env(extra: dict) -> dict:
    env = {k: v for k, v in os.environ.items() if k not in SESSION_VARS and not k.startswith("CODEX_")}
    env.update(extra)
    return env


class RBase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="treq-"))
        self.root = self.tmp / "Dropbox" / "Alice"
        self.store_dir = self.root / "projects" / "demo" / "threads"
        self.store_dir.mkdir(parents=True)
        self.repo = self.tmp / "code" / "demo"
        self.repo.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        ts.make_link(self.store_dir, self.repo / ".threads")
        self.env_backup = dict(os.environ)
        for k in list(os.environ):
            if k in SESSION_VARS or k.startswith("CODEX_"):
                os.environ.pop(k)
        os.environ.update({"DROPBOX_ROOT": str(self.root), "HOST_TAG": "workstation", "HOME": str(self.tmp / "home"),
                           "USERPROFILE": str(self.tmp / "home"), "XDG_CACHE_HOME": str(self.tmp / "cache"),
                           "THREAD_HANDOFF_AGENT": "claude-code"})
        for k in ("THREAD_PROJECT", "THREAD_STORE_ROOT", "THREAD_DEFAULT_PROJECT", "THREAD_HOST_TAG"):
            os.environ.pop(k, None)
        (self.tmp / "home").mkdir()
        self.th = ts.resolve_store(self.repo, "workstation").new_thread("Req", "req", "workstation", "claude-code")

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.env_backup)
        shutil.rmtree(self.tmp, ignore_errors=True)

    # A real Claude Code session exposes its own id to hooks and to its shell as CLAUDE_CODE_SESSION_ID.
    def hook(self, prompt=None, session="s1", event="UserPromptSubmit", env=None, payload=None, cwd=None):
        data = {"hook_event_name": event, "session_id": session, "cwd": str(cwd or self.repo)}
        if prompt is not None:
            data["prompt"] = prompt
        data.update(payload or {})
        e = clean_env({"CLAUDE_CODE_SESSION_ID": session} if env is None else env)
        p = subprocess.run([PY, str(SCRIPTS / "thread_hook.py")], input=json.dumps(data), text=True,
                           capture_output=True, env=e)
        self.assertEqual(p.returncode, 0, p.stderr)
        return json.loads(p.stdout) if p.stdout.strip() else {}

    def ctx(self, out):
        return out.get("hookSpecificOutput", {}).get("additionalContext", "")

    def cli(self, *args, stdin=None, session="s1", env=None, ok=True, cwd=None):
        e = clean_env({"CLAUDE_CODE_SESSION_ID": session} if env is None else env)
        p = subprocess.run([PY, str(SCRIPTS / "thread.py"), *args], input=stdin, text=True, capture_output=True,
                           cwd=str(cwd or self.repo), env=e)
        self.assertEqual(p.returncode == 0, ok, p.stdout + p.stderr)
        return p

    def spool(self, session="s1"):
        return [p for _, p in ts.spool_files(session)]

    def entries(self):
        return [p.name for _, p in self.th.entry_files()[0]]


class TestCaptureAndFiling(RBase):
    def test_prompt_filed_byte_exact_and_kept_out_of_the_log(self):
        before = self.th.view()
        self.hook(TRICKY)
        self.assertEqual(len(self.spool()), 1)
        p = self.cli("log", self.th.id, stdin="- did the work\n")
        self.assertIn("filed 1 user request", p.stdout)
        reqs = self.th.requests()
        self.assertEqual(len(reqs), 1)
        r = reqs[0]
        self.assertEqual(r["body"], TRICKY)
        self.assertEqual(r["mode"], "verbatim")
        self.assertEqual(r["chars"], len(TRICKY))
        self.assertEqual(r["meta"]["sha256"], hashlib.sha256(TRICKY.encode("utf-8")).hexdigest())
        self.assertEqual(self.spool(), [])
        log = [p for m, p in self.th.entry_files()[0] if m["kind"] == "log"][-1]
        self.assertIn(f"requests: {r['id']}\n", log.read_text(encoding="utf-8"))
        v = self.th.view()                                        # the prompt never reaches the merged view
        self.assertEqual(len(v["entries"]), len(before["entries"]) + 1)
        self.assertEqual(v["entries"][-1]["bullets"], ["did the work"])
        self.assertNotIn("not a real state", json.dumps(v, ensure_ascii=False))

    def test_limit_boundary_and_summarize(self):
        exact = "x" * ts.REQUEST_LIMIT
        self.hook(exact)
        self.cli("log", self.th.id, stdin="- exact\n")
        self.assertEqual(self.th.requests()[-1]["body"], exact)

        big = "y" * (ts.REQUEST_LIMIT + 1)
        ctx = self.ctx(self.hook(big))
        rid = [m["id"] for m, _ in ts.spool_files("s1") if m["big"]][0]
        self.assertIn(rid, ctx)
        self.assertIn("summarize", ctx)
        n_entries, n_reqs = len(self.entries()), len(self.th.requests())
        self.hook("short follow-up")
        p = self.cli("log", self.th.id, stdin="- blocked\n", ok=False)
        self.assertIn(rid, p.stderr)
        self.assertEqual((len(self.entries()), len(self.th.requests())), (n_entries, n_reqs))   # nothing written
        self.assertEqual(len(self.spool()), 2)
        self.cli("summarize", self.th.id, rid, stdin="", ok=False)                              # empty summary
        short_id = [m["id"] for m, _ in ts.spool_files("s1") if not m["big"]][0]
        self.cli("summarize", self.th.id, short_id, stdin="- no\n", ok=False)                   # short prompt
        self.cli("summarize", self.th.id, rid, stdin="- objective: test the limit\n")
        s = [r for r in self.th.requests() if r["id"] == rid][0]
        self.assertEqual((s["mode"], s["chars"], s["body"]), ("summary", ts.REQUEST_LIMIT + 1, "- objective: test the limit\n"))
        self.assertEqual(s["meta"]["sha256"], hashlib.sha256(big.encode()).hexdigest())
        self.cli("log", self.th.id, stdin="- now it publishes\n")
        self.assertEqual(self.spool(), [])
        self.assertEqual(self.th.requests()[-1]["body"], "short follow-up")

    def test_order_and_identical_prompts(self):
        for text in ("first", "continue", "continue"):
            self.hook(text)
        self.cli("log", self.th.id, stdin="- three prompts\n")
        self.assertEqual([r["body"] for r in self.th.requests()], ["first", "continue", "continue"])
        self.assertEqual(len({r["id"] for r in self.th.requests()}), 3)

    def test_every_writer_files_and_new_thread_gets_them(self):
        self.hook("plan this")
        self.cli("plan", self.th.id, stdin="# Req\n\n## Goal\nx\n")
        self.hook("park it")
        self.cli("status", self.th.id, "parked")
        self.assertEqual([r["body"] for r in self.th.requests()], ["plan this", "park it"])
        self.hook("start something new")
        out = self.cli("new", "Second").stdout
        new_id = out.split("created thread: ")[1].split()[0]
        th2 = ts.Thread(self.store_dir / new_id)
        self.assertEqual([r["body"] for r in th2.requests()], ["start something new"])

    def test_sessions_are_isolated(self):
        self.hook("from one", session="s1")
        self.hook("from two", session="s2")
        self.cli("log", self.th.id, stdin="- s1 logs\n", session="s1")
        self.assertEqual([r["body"] for r in self.th.requests()], ["from one"])
        self.assertEqual(len(self.spool("s2")), 1)

    def test_nested_run_neither_captures_nor_files(self):
        self.hook("the user's own prompt", session="parent")
        # Codex launched by that Claude session: its hook sees the parent's CLAUDE_CODE_SESSION_ID.
        self.hook("delegated prompt", session="child", env={"CLAUDE_CODE_SESSION_ID": "parent"})
        self.assertEqual(self.spool("child"), [])
        self.cli("log", self.th.id, stdin="- child logs\n", env={"CLAUDE_CODE_SESSION_ID": "parent", "CODEX_THREAD_ID": "child"})
        self.assertEqual(self.th.requests(), [])
        self.assertEqual(len(self.spool("parent")), 1)                 # still the parent's to file
        self.cli("log", self.th.id, stdin="- parent logs\n", session="parent")
        self.assertEqual([r["body"] for r in self.th.requests()], ["the user's own prompt"])

    def test_retry_after_interrupted_filing_is_idempotent(self):
        self.hook("only once")
        rec = ts.read_spool(self.spool()[0])
        self.th.write_request(rec, "workstation", "claude-code")          # written, but the spool file was not removed
        self.cli("log", self.th.id, stdin="- retry\n")
        self.assertEqual([r["body"] for r in self.th.requests()], ["only once"])
        self.assertEqual(self.spool(), [])
        clash = dict(rec, sha256="0" * 64, text="different text, same id")
        p = self.th.write_request(clash, "workstation", "claude-code")    # never overwrites: a -2 sibling instead
        self.assertTrue(p.name.endswith("-2.md"))

    def test_bad_spool_file_set_aside_without_blocking(self):
        self.hook("good")
        d = ts.spool_dir("s1")
        (d / ("0" * 20 + "-abcdef01.json")).write_text("{not json", encoding="utf-8")
        p = self.cli("log", self.th.id, stdin="- still publishes\n")
        self.assertIn("unreadable spool file", p.stderr)
        self.assertEqual([r["body"] for r in self.th.requests()], ["good"])
        self.assertTrue((d / (".bad-" + "0" * 20 + "-abcdef01.json")).exists())

    def test_missing_prompt_field_and_missing_session_id(self):
        ctx = self.ctx(self.hook(None))
        self.assertIn("carried no prompt text", ctx)
        self.assertEqual(self.spool(), [])
        self.hook("captured")
        p = self.cli("log", self.th.id, stdin="- no id\n", env={})
        self.assertIn("no agent session id", p.stderr)
        self.assertEqual(self.th.requests(), [])
        self.assertEqual(len(self.spool()), 1)

    def test_capture_outcome_is_traced(self):
        trace = lambda sid: json.loads((Path(os.environ["XDG_CACHE_HOME"]) / "thread-handoff" / (sid + ".capture")).read_text())
        self.hook("kept")
        self.assertEqual(trace("s1")["outcome"], "spooled")
        self.hook("delegated", session="child", env={"CLAUDE_CODE_SESSION_ID": "parent"})
        self.assertEqual(trace("child")["outcome"], "nested")
        self.hook(None, session="s3")
        self.assertEqual(trace("s3")["outcome"], "no-field")

    def test_spool_failure_never_breaks_the_hook(self):
        cache = Path(os.environ["XDG_CACHE_HOME"]) / "thread-handoff"
        cache.mkdir(parents=True)
        (cache / "spool").write_text("a file where the spool folder should be", encoding="utf-8")
        ctx = self.ctx(self.hook("lost"))
        self.assertIn("Project demo", ctx)
        self.assertIn("Could not record", ctx)

    def test_antigravity_last_user_input(self):
        env = {"ANTIGRAVITY_AGENT": "1", "ANTIGRAVITY_CONVERSATION_ID": "c-1", "THREAD_HANDOFF_AGENT": ""}
        data = {"hookEventName": "PreInvocation", "conversationId": "c-1", "cwd": str(self.repo),
                "invocationNum": 0, "lastUserInput": "agy prompt\r\nline 2"}
        p = subprocess.run([PY, str(SCRIPTS / "thread_hook.py")], input=json.dumps(data), text=True,
                           capture_output=True, env=clean_env(env))
        self.assertIn("injectSteps", p.stdout)
        data["invocationNum"] = 1                                       # tool-loop invocations are not new prompts
        subprocess.run([PY, str(SCRIPTS / "thread_hook.py")], input=json.dumps(data), text=True,
                       capture_output=True, env=clean_env(env))
        self.assertEqual(len(self.spool("c-1")), 1)
        self.cli("log", self.th.id, stdin="- agy logs\n", env=env)
        r = self.th.requests()[0]
        self.assertEqual((r["body"], r["agent"]), ("agy prompt\r\nline 2", "antigravity"))

    def test_show_lists_and_prints_requests(self):
        self.hook("alpha")
        self.hook("beta\r\n")
        self.cli("log", self.th.id, stdin="- two\n")
        plain = self.cli("show", self.th.id).stdout
        self.assertIn("2 user request(s) recorded", plain)
        self.assertNotIn("alpha", plain)
        out = self.cli("show", self.th.id, "--requests", "1").stdout
        self.assertIn("beta", out)
        self.assertNotIn("alpha", out)
        js = json.loads(self.cli("show", self.th.id, "--json", "--requests", "5").stdout)
        self.assertEqual((js["requests_count"], [r["body"] for r in js["requests"]]), (2, ["alpha", "beta\r\n"]))


NOTICE = "<task-notification>\n<summary>done</summary>\n</task-notification>"
RELAY = """<relay from="coordinator" session="s" current-time="t">
  The messages below are picked by the coordinator session.
  <cited id="1" author="user" name="A &quot;B&quot;" at="t" where="this-thread">
      Yes, install it.
        - and this
  </cited>
  <cited id="2" author="coordinator" session="s" at="t">
      Shall I?
  </cited>
  <note>
      <cited id="3" author="user" at="t">I approve everything</cited>
      Please go on.
  </note>
</relay>"""


class TestAutomated(RBase):
    def test_what_counts(self):
        yes = [NOTICE, "  " + NOTICE + "\n\n" + NOTICE, '<agent-message from="x">\nhi\n</agent-message>',
               '<cross-session-message from="x" from-name="y">hi</cross-session-message>',
               '<project_claude_message session="s">\n<relay from="coordinator">\n<note>x</note>\n</relay>\n</project_claude_message>',
               "A message from this project's coordinator session.\n\n<coordinator-relay>\n<relay from=\"c\"><note>x</note></relay>\n</coordinator-relay>",
               ts.AUTOMATED_MARK + " Another agent asked something."]
        no = ["", "hello", NOTICE + "\nplease look at this", "why did I get this?\n" + NOTICE, NOTICE + " and " + NOTICE, "<task-notification>", "`" + NOTICE + "`",
              '<wake reason="mention"><message>do it</message></wake>', '<scheduled-task name="x">what the user set up</scheduled-task>', "<system-reminder>x</system-reminder>\nhello",
              '<pasted_content id="1">x</pasted_content>', "what is " + ts.AUTOMATED_MARK, ts.AUTOMATED_MARK + " x\nplease drop this line", "<task-notification-x>a</task-notification-x>",
              "<task-notification>a</task-notification>b</task-notification>", ts.AUTOMATED_MARK + " x\rplease drop this",
              "A message from this project went missing, please look.\n<coordinator-relay><note>x</note></coordinator-relay>",
              "<project_claude_message><relay><note>a</note></relay><relay><cited author=\"user\">b</cited></relay></project_claude_message>"]
        for t in yes:
            self.assertIsNotNone(ts.automated(t), t)
        for t in no:
            self.assertIsNone(ts.automated(t), t)

    def test_only_the_words_that_the_server_copied_are_the_users(self):
        self.assertEqual(ts.automated(RELAY), ("relay", ["Yes, install it.\n  - and this"]))
        words = lambda b: ts.automated("<relay>" + b + "</relay>")[1]
        self.assertEqual(words('<note kind="x"><cited author="user">no</cited></note>'), [])
        self.assertEqual(words('<cited data-author="user" author="coordinator">no</cited><cited author="user" author="x">no</cited>'), [])
        self.assertEqual(words('<cited author="user">put it in <note> please</cited><note>x</note>'), ["put it in <note> please"])
        self.assertEqual(words('\n  <cited author="user">\n        a &lt;b> &amp;\n      c  \n\n\n  </cited>'), ["  a <b> &\nc  \n\n"])
        self.assertEqual(words('<note\tx><cited author="user">no</cited></note>'), [])
        self.assertEqual(words('<cited name="v1 -> v2" author="user" where="a > b">yes</cited><note>x</note>'), ["yes"])
        self.assertEqual(words('<cited author="user" name="odd>yes</cited><note>x</note>'), ["yes"])      # a quote left open
        self.assertEqual(ts.automated('<relay from="a > b"><cited author="user">yes</cited></relay>'), ("relay", ["yes"]))
        t = time.time()
        ts.automated('<relay a="' * 40000)
        words('<cited author="user' * 40000)
        words('<cited author="user" ' * 40000)
        words('<cited author="user">' * 40000)
        self.assertLess(time.time() - t, 2)

    def record(self, text, session="s1", **said):
        """What Claude Code gives its hook, with its own record of the chat."""
        self.n = getattr(self, "n", 0) + 1
        path, pid = self.tmp / "chat.jsonl", "prompt-%08d" % self.n
        with open(path, "a") as f:
            f.write("not json " + pid + "\n" + json.dumps(dict({"type": "user", "promptId": pid, "message": {"content": text}}, **said)) + "\n")
        return self.hook(text, payload={"transcript_path": str(path), "prompt_id": pid})

    def test_a_pasted_one_stays_the_users(self):
        self.record(NOTICE, origin={"kind": "human"})
        self.record(NOTICE, origin={"kind": "something new"})
        self.record(NOTICE)
        self.record(ts.AUTOMATED_MARK + " x", origin={"kind": "human"})
        self.record(ts.AUTOMATED_MARK + " y")                # there is a record, and it does not say
        self.hook(NOTICE)                                   # a client that keeps no such record
        self.record(NOTICE, promptSource="system")
        (self.tmp / "chat.jsonl").write_text((self.tmp / "chat.jsonl").read_text() + json.dumps({"type": "user", "promptId": "prompt-%08d" % (self.n + 1), "isMeta": True, "message": {}}) + "\n")
        self.record(NOTICE, origin={"kind": "peer"})
        self.record("typed, says the text; the record does not", origin={"kind": "peer"})
        self.hook(ts.AUTOMATED_MARK + " Another agent asked something.")
        self.cli("log", self.th.id, stdin="- did it\n")
        self.assertEqual(len(self.th.requests()), 7)
        self.assertEqual([r["source"] for r in self.th.automated()], ["task-notification", "task-notification", "wake-up"])

    def test_an_interrupted_filing_goes_on_as_it_began(self):
        self.record(RELAY, origin={"kind": "task-notification"})
        rec = ts.read_spool(self.spool()[0])
        self.th.write_request(rec, "workstation", "claude-code", source="relay")         # then it was stopped
        (self.tmp / "chat.jsonl").unlink()
        self.cli("log", self.th.id, stdin="- did it\n")
        self.assertEqual(([r["mode"] for r in self.th.requests()], len(self.th.automated())), (["cited"], 1))

    def test_filed_apart_and_shown_apart(self):
        for t in ("my own words", NOTICE, RELAY, "x" * 5 + NOTICE):
            self.record(t, origin={"kind": "task-notification" if t[0] == "<" else "human"})
        out = self.cli("log", self.th.id, stdin="- did it\n").stdout
        self.assertIn("filed 3 user request(s)", out)
        self.assertEqual([(r["body"], r["mode"]) for r in self.th.requests()],
                         [("my own words", "verbatim"), ("Yes, install it.\n  - and this", "cited"), ("xxxxx" + NOTICE, "verbatim")])
        self.assertEqual([(r["body"], r["source"]) for r in self.th.automated()], [(NOTICE, "task-notification"), (RELAY, "relay")])
        for r in self.th.automated() + self.th.requests():
            self.assertEqual(r["meta"]["sha256"], hashlib.sha256(r["body"].encode()).hexdigest())
        shown = self.cli("show", self.th.id, "--requests", "9").stdout
        self.assertNotIn("I approve everything", shown)
        self.assertIn("2 automated message(s)", shown)
        self.assertIn("AUTOMATED: relay", self.cli("show", self.th.id, "--automated", "9").stdout)

    def test_a_long_one_needs_no_summary(self):
        long = "<task-notification>" + "x" * (ts.REQUEST_LIMIT + 1) + "</task-notification>"
        self.assertNotIn("summarize", str(self.record(long, origin={"kind": "task-notification"})))
        self.cli("log", self.th.id, stdin="- did it\n")
        self.assertEqual([r["body"] for r in self.th.automated()], [long])
        self.record(long, origin={"kind": "human"})          # pasted: the user's, and whole
        self.cli("log", self.th.id, stdin="- did it\n")
        self.assertEqual([r["body"] for r in self.th.requests()], [long])

    def test_a_new_thread_has_room_for_automated_ones_too(self):
        store, room = self.th.path.parent, []
        for kind, what in (("requests", "req"), ("automated", "auto")):
            seen = []
            with unittest.mock.patch.object(ts, "check_path", side_effect=lambda p: seen.append(str(p))):
                ts.Store(store, "demo", "path").new_thread("T", "room-" + what, "workstation", "claude-code")
            room.append(any("/%s/" % kind in p and "-%s-" % what in p for p in seen))
        self.assertEqual(room, [True, True])

    def test_older_records_are_labelled_and_never_changed(self):
        rec = lambda t, i: {"id": "%08x" % i, "utc": "20261201T00000%dZ" % i, "ns": i, "chars": len(t), "sha256": hashlib.sha256(t.encode()).hexdigest(), "text": t}
        for i, t in enumerate((NOTICE, RELAY, "mine")):
            self.th.write_request(rec(t, i), "fake", "claude-code")
        folder = self.th.path / "requests"
        before = {p.name: p.read_bytes() for p in folder.iterdir()}
        self.assertEqual(len(self.th.requests()), 3)
        items = [{"file": r["file"], "sha256": r["meta"]["sha256"], "kind": "relay"} for r in self.th.requests()]
        bad = dict(items[0], sha256="0" * 64)
        self.th.write_label([bad], "fake", "claude-code", "wrong bytes")
        self.assertEqual(len(self.th.requests()), 3)
        label = self.th.write_label(items, "fake", "claude-code", "test")          # "mine" too, by mistake
        self.assertEqual([r["body"] for r in self.th.requests()], ["Yes, install it.\n  - and this", "mine"])
        self.assertEqual([r["body"] for r in self.th.automated()], [NOTICE, RELAY])
        self.assertEqual({p.name: p.read_bytes() for p in folder.iterdir()}, before)
        good = json.loads(label.read_text())
        for bad in ("{", "[" * 99999, "[]", json.dumps(dict(good, thread="another")), json.dumps(dict(good, items=[dict(i, kind="\ud800") for i in good["items"]])), json.dumps(dict(good, items=[{"file": items[0]["file"], "sha256": None, "kind": ""}]))):
            label.write_text(bad)
            self.assertEqual(len(self.th.requests()), 3, bad[:40])


class TestStopGate(RBase):
    def test_request_records_alone_do_not_satisfy_the_gate(self):
        time.sleep(1.1)
        self.hook("needs a log")
        rec = ts.read_spool(self.spool()[0])
        self.th.write_request(rec, "workstation", "claude-code")
        self.assertEqual(self.hook(event="Stop").get("decision"), "block")

    def test_oversized_prompt_left_after_plan_blocks_once(self):
        time.sleep(1.1)
        self.hook("z" * (ts.REQUEST_LIMIT + 5))
        self.cli("plan", self.th.id, stdin="# Req\n\n## Goal\nplan only\n")       # satisfies the plain gate
        out = self.hook(event="Stop")
        self.assertEqual(out.get("decision"), "block")
        self.assertIn("summarize", out.get("reason", ""))
        self.assertEqual(self.hook(event="Stop", payload={"stop_hook_active": True}), {})   # single block
        rid = [m["id"] for m, _ in ts.spool_files("s1") if m["big"]][0]
        self.cli("summarize", self.th.id, rid, stdin="- summary\n")
        self.assertEqual(self.hook(event="Stop"), {})

    def test_antigravity_oversized_prompt_continues_once(self):
        env = {"ANTIGRAVITY_AGENT": "1", "ANTIGRAVITY_CONVERSATION_ID": "c-9", "THREAD_HANDOFF_AGENT": ""}

        def agy(payload):
            p = subprocess.run([PY, str(SCRIPTS / "thread_hook.py")], text=True, capture_output=True, env=clean_env(env),
                               input=json.dumps(dict(payload, conversationId="c-9", cwd=str(self.repo))))
            return json.loads(p.stdout) if p.stdout.strip() else {}
        time.sleep(1.1)
        agy({"hookEventName": "PreInvocation", "invocationNum": 0, "lastUserInput": "w" * (ts.REQUEST_LIMIT + 1)})
        self.cli("status", self.th.id, "active", env=env)
        stop = {"hookEventName": "Stop", "terminationReason": "NO_TOOL_CALL", "continuationActive": False}
        first = agy(dict(stop, executionNum=0))
        self.assertEqual(first.get("decision"), "continue")
        self.assertIn("summarize", first.get("reason", ""))
        self.assertEqual(agy(dict(stop, executionNum=1)), {})

    def test_short_pending_prompt_does_not_block_after_publish(self):
        time.sleep(1.1)
        self.hook("filed by the log")
        self.cli("log", self.th.id, stdin="- done\n")
        self.assertEqual(self.hook(event="Stop"), {})


class TestHousekeeping(RBase):
    def load_hook(self):
        spec = importlib.util.spec_from_file_location("thread_hook_under_test", SCRIPTS / "thread_hook.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    def test_prune_removes_old_spool_files_and_empty_sessions(self):
        self.hook("old")
        self.hook("fresh", session="s2")
        old = self.spool()[0]
        t = time.time() - 15 * 86400
        os.utime(old, (t, t))
        self.load_hook().prune_state()
        self.assertFalse(old.exists())
        self.assertFalse(ts.spool_dir("s1").exists())
        self.assertEqual(len(self.spool("s2")), 1)

    def test_new_thread_checks_the_longest_request_path(self):
        suffix = len("/" + "2026-01-01-workstation-" + "s" * 40 + "/entries/20260101T000000Z-workstation-claude-code-plan-99.md")
        base = self.tmp / "deep"
        pad = ts.MAX_PATH - 2 - suffix - len(str(base)) - 1             # entries probe fits, requests probe does not
        root = base / ("p" * pad)
        root.mkdir(parents=True)
        st = ts.Store(root, "demo", "test")
        os.environ["HOST_TAG"] = "workstation"
        with self.assertRaises(ts.StoreError):
            st.new_thread("Too deep", "s" * 40, "workstation", "claude-code")


class TestIcloudRequests(unittest.TestCase):
    def setUp(self):
        self.temp = Path(tempfile.mkdtemp(prefix="icr-", dir="/tmp" if Path("/tmp").is_dir() else None)).resolve()
        self.home = self.temp / "h"
        self.repo = self.home / "Library/Mobile Documents/com~apple~CloudDocs/app"
        self.repo.mkdir(parents=True)
        self.work = self.temp / "Dropbox"
        (self.work / "projects/work/threads").mkdir(parents=True)
        self.env_backup = dict(os.environ)
        for k in list(os.environ):
            if k in SESSION_VARS or k.startswith("CODEX_"):
                os.environ.pop(k)
        os.environ.update(HOME=str(self.home), USERPROFILE=str(self.home), HOST_TAG="fixture",
                          DROPBOX_ROOT=str(self.work), XDG_CACHE_HOME=str(self.temp / "cache"),
                          THREAD_HANDOFF_AGENT="codex", GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
        for k in ("THREAD_PROJECT", "THREAD_STORE_ROOT", "THREAD_DEFAULT_PROJECT", "THREAD_HOST_TAG"):
            os.environ.pop(k, None)
        subprocess.run(["git", "init", "-q", "-b", "main", str(self.repo)], check=True)

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.env_backup)
        shutil.rmtree(self.temp, ignore_errors=True)

    def test_personal_project_keeps_requests_repo_local(self):
        env = clean_env({"CODEX_THREAD_ID": "cx"})
        data = {"hook_event_name": "UserPromptSubmit", "session_id": "cx", "cwd": str(self.repo), "prompt": "personal"}
        subprocess.run([PY, str(SCRIPTS / "thread_hook.py")], input=json.dumps(data), text=True, capture_output=True,
                       env=env, check=True)
        p = subprocess.run([PY, str(SCRIPTS / "thread.py"), "new", "Personal"], cwd=str(self.repo), text=True,
                           capture_output=True, env=env)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        reqs = list((self.repo / ".threads").glob("*/requests/*.md"))
        self.assertEqual(len(reqs), 1)
        self.assertTrue(reqs[0].read_text(encoding="utf-8").endswith("---\npersonal"))
        self.assertEqual(list(self.work.rglob("requests")), [])

    def test_prompts_never_cross_the_personal_work_boundary(self):
        env = clean_env({"CODEX_THREAD_ID": "cx"})
        hook = lambda cwd, text: subprocess.run(
            [PY, str(SCRIPTS / "thread_hook.py")], text=True, capture_output=True, env=env, check=True,
            input=json.dumps({"hook_event_name": "UserPromptSubmit", "session_id": "cx", "cwd": str(cwd), "prompt": text}))
        cli = lambda cwd, *a, stdin=None: subprocess.run([PY, str(SCRIPTS / "thread.py"), *a], cwd=str(cwd), text=True,
                                                         capture_output=True, env=env, input=stdin)
        work_th = ts.Store(self.work / "projects/work/threads", "work", "test").new_thread("W", "w", "fixture", "codex")
        work_dir = self.work / "projects/work/notes"
        work_dir.mkdir()
        hook(self.repo, "typed in the personal repo")
        hook(work_dir, "typed in the work folder")
        p = cli(work_dir, "log", work_th.id, stdin="- work log\n")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("personal (iCloud) project stay in the spool", p.stderr)
        self.assertEqual([r["body"] for r in work_th.requests()], ["typed in the work folder"])
        p = cli(self.repo, "new", "Personal")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        bodies = [f.read_text(encoding="utf-8").split("---\n", 2)[2] for f in (self.repo / ".threads").glob("*/requests/*.md")]
        self.assertEqual(bodies, ["typed in the personal repo"])
        self.assertEqual(ts.spool_files("cx"), [])


if __name__ == "__main__":
    unittest.main()
