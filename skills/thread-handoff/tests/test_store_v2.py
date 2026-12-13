"""Gate 6 tests for thread store v2 (stdlib unittest; run: python3 -m unittest discover -s tests -v).

Covers: cross-host entry collisions, injected conflicted copy, zero-byte (stub) entry, path length and
Windows-illegal names, store resolution failures (real dir, dangling link, wrong target, alias realpath,
marker, env), cross-host resume merge, handoff publication + wait, and the Stop gate.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCRIPTS = HERE.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))
import threadstore as ts  # noqa: E402

PY = sys.executable


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="tsv2-"))
        self.root = self.tmp / "Dropbox" / "Alice"
        self.store_dir = self.root / "projects" / "demo" / "threads"
        self.store_dir.mkdir(parents=True)
        self.repo = self.tmp / "code" / "demo"
        self.repo.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        ts.make_link(self.store_dir, self.repo / ".threads")
        self.env_backup = dict(os.environ)
        os.environ.update({"DROPBOX_ROOT": str(self.root), "HOST_TAG": "macmini", "HOME": str(self.tmp / "home"),
                           "USERPROFILE": str(self.tmp / "home"),   # Path.home() on Windows
                           "XDG_CACHE_HOME": str(self.tmp / "cache"), "THREAD_HANDOFF_AGENT": "claude-code"})
        for k in ("THREAD_PROJECT", "THREAD_STORE_ROOT", "THREAD_DEFAULT_PROJECT", "THREAD_HOST_TAG"):
            os.environ.pop(k, None)
        (self.tmp / "home").mkdir()

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.env_backup)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def store(self):
        return ts.resolve_store(self.repo, os.environ["HOST_TAG"])

    def cli(self, *args, stdin=None, host="macmini", cwd=None, check=True):
        env = dict(os.environ, HOST_TAG=host)
        p = subprocess.run([PY, str(SCRIPTS / "thread.py"), *args], input=stdin, text=True, capture_output=True,
                           cwd=str(cwd or self.repo), env=env)
        if check and p.returncode:
            self.fail(f"thread.py {args} failed: {p.stdout}{p.stderr}")
        return p


class TestStoreRoot(Base):
    """v2.0.1: a host without Dropbox (HPC) resolves against its mirror; default project as last resort."""

    def mirror(self):
        m = self.tmp / "hpc-home" / "threads"
        (m / "projects" / "demo" / "threads").mkdir(parents=True)
        (m / "projects" / "hpc" / "threads").mkdir(parents=True)
        os.environ.pop("DROPBOX_ROOT")
        return m

    def relink(self, target):
        (os.rmdir if os.name == "nt" else os.unlink)(self.repo / ".threads")
        ts.make_link(target, self.repo / ".threads")

    def test_env_store_root_link(self):
        m = self.mirror()
        os.environ["THREAD_STORE_ROOT"] = str(m)
        self.relink(m / "projects" / "demo" / "threads")
        st = self.store()
        self.assertEqual((st.project, st.via), ("demo", "link"))
        self.assertEqual(st.path, (m / "projects" / "demo" / "threads").resolve())

    def test_config_store_root_and_wrong_target(self):
        m = self.mirror()
        cfg = self.tmp / "home" / ".config" / "thread-handoff"
        cfg.mkdir(parents=True)
        (cfg / "store-root").write_text(str(m) + "\n", encoding="utf-8")
        self.assertEqual(ts.store_root(), m.resolve())
        with self.assertRaises(ts.StoreError):       # link still points into the Dropbox tree, not the mirror
            self.store()

    def test_no_root_refuses_link(self):
        self.mirror()
        with self.assertRaises(ts.StoreError):
            self.store()

    def test_default_project_outside_repos(self):
        m = self.mirror()
        os.environ["THREAD_STORE_ROOT"] = str(m)
        elsewhere = self.tmp / "scratch" / "job"
        elsewhere.mkdir(parents=True)
        self.assertIsNone(ts.resolve_store(elsewhere, "hpc"))
        os.environ["THREAD_DEFAULT_PROJECT"] = "hpc"
        st = ts.resolve_store(elsewhere, "hpc")
        self.assertEqual((st.project, st.via), ("hpc", "default"))
        self.relink(m / "projects" / "demo" / "threads")
        self.assertEqual(self.store().project, "demo")      # a linked repo still wins

    def test_default_project_missing_store(self):
        os.environ["THREAD_DEFAULT_PROJECT"] = "nope"
        elsewhere = self.tmp / "elsewhere"
        elsewhere.mkdir()
        with self.assertRaises(ts.StoreError):
            ts.resolve_store(elsewhere, "macmini")

    def test_link_command_uses_store_root(self):
        m = self.mirror()
        os.environ["THREAD_STORE_ROOT"] = str(m)
        (os.rmdir if os.name == "nt" else os.unlink)(self.repo / ".threads")
        self.cli("link", "demo", host="hpc")
        self.assertEqual(self.store().path, (m / "projects" / "demo" / "threads").resolve())


class TestResolution(Base):
    def test_link_resolves(self):
        st = self.store()
        self.assertEqual(st.project, "demo")
        self.assertEqual(st.path, self.store_dir.resolve())

    def test_alias_realpath(self):
        alias = self.tmp / "alias"
        ts.make_link(self.root, alias)          # e.g. ~/mit -> Dropbox personal root
        os.environ["DROPBOX_ROOT"] = str(alias)
        self.assertEqual(self.store().path, self.store_dir.resolve())

    def test_real_directory_refused(self):
        (os.rmdir if os.name == "nt" else os.unlink)(self.repo / ".threads")
        (self.repo / ".threads").mkdir()
        with self.assertRaises(ts.StoreError):
            self.store()

    def test_dangling_link_refused(self):
        (os.rmdir if os.name == "nt" else os.unlink)(self.repo / ".threads")
        gone = self.tmp / "unmounted" / "threads"
        gone.mkdir(parents=True)
        ts.make_link(gone, self.repo / ".threads")
        shutil.rmtree(self.tmp / "unmounted")   # simulates an unmounted volume
        with self.assertRaises(ts.StoreError):
            self.store()

    def test_wrong_target_refused(self):
        (os.rmdir if os.name == "nt" else os.unlink)(self.repo / ".threads")
        other = self.tmp / "elsewhere" / "threads"
        other.mkdir(parents=True)
        ts.make_link(other, self.repo / ".threads")
        with self.assertRaises(ts.StoreError):
            self.store()

    def test_marker_and_env(self):
        folder = self.root / "notes"
        folder.mkdir()
        (folder / ".threads-project").write_text("demo\n")
        self.assertEqual(ts.resolve_store(folder, "macmini").project, "demo")
        os.environ["THREAD_PROJECT"] = "demo"
        self.assertEqual(ts.resolve_store(self.tmp, "macmini").via, "env")

    def test_legacy_dir_in_non_repo_refused(self):
        folder = self.root / "oldstore"
        (folder / ".threads").mkdir(parents=True)
        with self.assertRaises(ts.StoreError):
            ts.resolve_store(folder, "macmini")

    def test_host_tag_required_for_writes(self):
        os.environ.pop("HOST_TAG")
        with self.assertRaises(ts.StoreError):
            ts.host_tag(required=True)
        p = self.cli("new", "x", check=False, host="")
        self.assertNotEqual(p.returncode, 0)


class TestEntries(Base):
    def test_cross_host_same_second_no_collision(self):
        th = self.store().new_thread("T", "t", "macmini", "claude-code")
        a = th.write_entry("log", "### 2026-10-02 10:00 EDT · claude-code · m · `main`@`abc`\n- a\n", "macmini", "claude-code")
        b = th.write_entry("log", "### 2026-10-02 10:00 EDT · codex · i · `main`@`abc`\n- b\n", "imac", "codex")
        c = th.write_entry("log", "### 2026-10-02 10:00 EDT · claude-code · m · `main`@`abc`\n- c\n", "macmini", "claude-code")
        self.assertEqual(len({a, b, c}), 3)
        self.assertTrue(all(ts.ENTRY_RE.match(p.name) for p in (a, b, c)))
        with self.assertRaises(FileExistsError):
            ts.publish(a, "overwrite attempt")
        self.assertIn("- a", a.read_text())
        self.assertFalse([n for n in os.listdir(th.path / "entries") if n.startswith(".partial")])

    def test_conflicted_and_zero_byte_skipped(self):
        th = self.store().new_thread("T", "t", "macmini", "claude-code")
        good = th.write_entry("log", "### 2026-10-02 10:00 EDT · claude-code · m · `main`@`abc`\n- real\n", "macmini", "claude-code")
        (th.path / "entries" / (good.stem + " (Ruidong Chen's conflicted copy 2026-10-02).md")).write_text("- bogus\n")
        (th.path / "entries" / "20261002T150000Z-imac-codex-log.md").write_text("")
        v = th.view()
        texts = [b for e in v["entries"] for b in e["bullets"]]
        self.assertIn("real", texts)
        self.assertNotIn("bogus", texts)
        self.assertEqual(len(v["skipped"]), 2)

    def test_names_and_lengths(self):
        for bad in ("a:b", "CON", "nul.txt", "trail.", "trail ", "x" * 61):
            with self.assertRaises(ts.StoreError, msg=bad):
                ts.check_name(bad)
        with self.assertRaises(ts.StoreError):
            ts.check_path(Path("/" + "a" * 250) / "f.md")

    def test_cross_host_resume_merge(self):
        p = self.cli("new", "Resume me", "--slug", "resume-me")
        tid = next(l.split(": ", 1)[1] for l in p.stdout.splitlines() if l.startswith("created thread"))
        self.cli("log", tid, stdin="- did A\n## Current state\n- Working on: A\n- Next action: B\n")
        time.sleep(1.1)
        self.cli("log", tid, stdin="- Resumed on imac via codex.\n- did B\n## Current state\n- Working on: B\n- Next action: C\n",
                 host="imac")
        self.cli("plan", tid, stdin="# Resume me\n| | |\n|---|---|\n| Status | active |\n## Steps\n- [x] 1. A\n- [ ] 2. B\n", host="imac")
        v = self.store().find(tid).view()
        self.assertEqual(v["current"]["working on"], "B")
        self.assertEqual((v["steps_done"], v["steps_total"]), (1, 2))
        bullets = [b for e in v["entries"] for b in e["bullets"]]
        self.assertLess(bullets.index("did A"), bullets.index("did B"))
        hosts = {n.split("-")[1] for n in os.listdir(self.store_dir / tid / "entries")}
        self.assertEqual(hosts, {"macmini", "imac"})
        self.cli("status", tid, "parked", host="imac")
        self.assertEqual(self.store().find(tid).view()["status"], "parked")

    def test_handoff_publish_and_wait(self):
        th = self.store().new_thread("H", "h", "macmini", "claude-code")
        after = ts.utc_now()
        time.sleep(1.1)
        miss = self.cli("wait-handoff", th.id, "--after", after, "--timeout", "1", "--poll", "0.2", check=False)
        self.assertNotEqual(miss.returncode, 0)
        self.cli("log", th.id, "--kind", "handoff", stdin="- job finished; results at /x\n", host="hpc")
        hit = self.cli("wait-handoff", th.id, "--after", after, "--timeout", "5", "--poll", "0.2")
        self.assertTrue(hit.stdout.strip().endswith("-handoff.md"))

    def test_legacy_files_read(self):
        d = self.store_dir / "2026-09-01-old"
        (d / "entries").mkdir(parents=True)
        (d / "plan.legacy.md").write_text("# Old\n| | |\n|---|---|\n| Status | done |\n## Steps\n- [x] 1. a\n")
        (d / "progress.legacy.md").write_text(
            "# Progress — Old\n## Current state\n- Working on: finished\n## Log\n"
            "### 2026-09-01 10:00 EDT · codex · MBP · `main`@`abc`\n- legacy bullet\n")
        v = ts.Thread(d).view()
        self.assertEqual((v["title"], v["status"], v["current"]["working on"]), ("Old", "done", "finished"))
        self.assertEqual(v["entries"][0]["bullets"], ["legacy bullet"])


class TestDefaultPlacement(Base):
    """v2.2: a folder under projects/<p>/ belongs to <p>; any other unbound folder logs to projects/scratch."""

    def scratch(self):
        (self.root / "projects" / "scratch" / "threads").mkdir(parents=True)

    def folder(self, *parts):
        d = self.tmp.joinpath(*parts)
        d.mkdir(parents=True, exist_ok=True)
        return d

    def test_path_inference_and_symlinked_output(self):
        data = self.root / "projects" / "demo" / "data" / "output" / "deck"
        data.mkdir(parents=True)
        st = ts.resolve_store(data, "macmini")
        self.assertEqual((st.project, st.via), ("demo", "path"))
        ts.make_link(data.parent, self.repo / "output")             # clone/output -> projects/demo/data/output
        self.assertEqual(ts.resolve_store(self.repo / "output", "macmini").project, "demo")

    def test_marker_beats_path_and_missing_store_is_not_inferred(self):
        (self.root / "projects" / "other" / "threads").mkdir(parents=True)
        data = self.root / "projects" / "demo" / "data"
        data.mkdir(parents=True)
        (data / ".threads-project").write_text("other\n")
        self.assertEqual(ts.resolve_store(data, "macmini").project, "other")
        nostore = self.root / "projects" / "nostore" / "data"
        nostore.mkdir(parents=True)
        self.assertIsNone(ts.resolve_store(nostore, "macmini"))

    def test_fallback_scratch(self):
        task = self.folder("icloud", "Codex", "2026-10-04", "task", "electro")
        self.assertIsNone(ts.resolve_store(task, "macmini"))        # no projects/scratch yet: stay quiet, never raise
        self.scratch()
        st = ts.resolve_store(task, "macmini")
        self.assertEqual((st.project, st.via), ("scratch", "fallback"))
        self.assertEqual(self.store().project, "demo")              # a linked clone still wins
        os.environ["THREAD_DEFAULT_PROJECT"] = "demo"
        self.assertEqual(ts.resolve_store(task, "macmini").via, "default")   # a configured default beats the fallback

    def test_bind(self):
        self.scratch()
        task = self.folder("icloud", "task")
        self.assertEqual(self.cli("bind", "demo", cwd=task).returncode, 0)
        self.assertEqual((ts.resolve_store(task, "macmini").project, ts.resolve_store(task, "macmini").via), ("demo", "marker"))
        self.assertEqual(self.cli("bind", "demo", cwd=task).returncode, 0)              # idempotent
        self.assertNotEqual(self.cli("bind", "scratch", cwd=task, check=False).returncode, 0)   # needs --rebind
        self.assertEqual(self.cli("bind", "scratch", "--rebind", cwd=task).returncode, 0)
        self.assertEqual(ts.resolve_store(task, "macmini").project, "scratch")
        for bad in ("nope", "../demo"):
            self.assertNotEqual(self.cli("bind", bad, cwd=self.folder("other"), check=False).returncode, 0)
        self.assertNotEqual(self.cli("bind", "demo", cwd=self.repo, check=False).returncode, 0)   # clones use `link`
        inside = self.root / "projects" / "demo" / "data"
        inside.mkdir(parents=True)
        self.assertNotEqual(self.cli("bind", "demo", cwd=inside, check=False).returncode, 0)


class TestStopGate(Base):
    def hook(self, event, session="s1", stop_active=False, cwd=None):
        data = {"hook_event_name": event, "session_id": session, "cwd": str(cwd or self.repo), "stop_hook_active": stop_active}
        p = subprocess.run([PY, str(SCRIPTS / "thread_hook.py")], input=json.dumps(data), text=True,
                           capture_output=True, env=dict(os.environ))
        return json.loads(p.stdout) if p.stdout.strip() else {}

    def test_gate_blocks_then_passes(self):
        th = self.store().new_thread("G", "g", "macmini", "claude-code")
        time.sleep(1.1)
        ctx = self.hook("UserPromptSubmit")
        self.assertIn("Project demo", ctx["hookSpecificOutput"]["additionalContext"])
        self.assertEqual(self.hook("Stop").get("decision"), "block")
        self.assertEqual(self.hook("Stop", stop_active=True), {})
        self.cli("log", th.id, stdin="- did it\n")
        self.assertEqual(self.hook("Stop"), {})
        self.assertIn(th.id, self.hook("UserPromptSubmit")["hookSpecificOutput"]["additionalContext"])

    def test_fallback_hint_and_soft_gate(self):
        (self.root / "projects" / "scratch" / "threads").mkdir(parents=True)
        task = self.tmp / "icloud" / "task"
        task.mkdir(parents=True)
        ctx = self.hook("UserPromptSubmit", cwd=task)["hookSpecificOutput"]["additionalContext"]
        self.assertIn("catch-all `scratch`", ctx)
        self.assertIn("demo", ctx)                                   # lists the projects it could bind to
        self.assertEqual(self.hook("Stop", cwd=task), {})            # no thread yet in the catch-all: nothing to enforce
        self.assertNotIn("catch-all", self.hook("UserPromptSubmit")["hookSpecificOutput"]["additionalContext"])  # linked clone
        th = ts.resolve_store(task, "macmini").new_thread("T", "t", "macmini", "claude-code")
        self.cli("log", th.id, stdin="- first\n", cwd=task)
        self.assertEqual(self.hook("Stop", cwd=task), {})            # entry found: session is now bound to the thread
        time.sleep(3.2)                                              # clear of the hook's 2 s grace window (timestamps truncate to seconds)
        self.hook("UserPromptSubmit", cwd=task)
        self.assertEqual(self.hook("Stop", cwd=task).get("decision"), "block")   # next turn without an entry is gated

    def test_other_hosts_entry_does_not_satisfy_gate(self):
        th = self.store().new_thread("G", "g", "macmini", "claude-code")
        self.hook("UserPromptSubmit")
        self.cli("log", th.id, stdin="- someone else\n", host="imac")
        self.assertEqual(self.hook("Stop").get("decision"), "block")

    def test_store_problem_reported_not_trapped(self):
        (os.rmdir if os.name == "nt" else os.unlink)(self.repo / ".threads")
        (self.repo / ".threads").mkdir()
        self.assertIn("STORE PROBLEM", self.hook("UserPromptSubmit")["hookSpecificOutput"]["additionalContext"])
        self.assertEqual(self.hook("Stop"), {})


class TestAntigravityAndConcurrency(Base):
    def agy_hook(self, payload, env_extra=None):
        env = dict(os.environ)
        env.pop("THREAD_HANDOFF_AGENT", None)
        env["ANTIGRAVITY_AGENT"] = "1"
        if payload.get("conversationId"):
            env["ANTIGRAVITY_CONVERSATION_ID"] = payload["conversationId"]
        env.update(env_extra or {})
        p = subprocess.run([PY, str(SCRIPTS / "thread_hook.py")], input=json.dumps(payload), text=True,
                           capture_output=True, env=env)
        self.assertEqual(p.returncode, 0, p.stderr)
        return json.loads(p.stdout) if p.stdout.strip() else None

    def test_detect_agent_antigravity_and_override(self):
        old = dict(os.environ)
        try:
            for k in ("THREAD_HANDOFF_AGENT", "CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "CODEX_SANDBOX"):
                os.environ.pop(k, None)
            os.environ["ANTIGRAVITY_AGENT"] = "1"
            self.assertEqual(ts.detect_agent(), "antigravity")
            os.environ["THREAD_HANDOFF_AGENT"] = "custom-agent"
            self.assertEqual(ts.detect_agent(), "custom-agent")
        finally:
            os.environ.clear()
            os.environ.update(old)

    def test_antigravity_preinvocation_and_stop_loop_guards(self):
        th = self.store().new_thread("AGY", "agy", "macmini", "antigravity")
        time.sleep(1.1)
        # invocationNum == 0 injects systemMessage
        first = self.agy_hook({"hookEventName": "PreInvocation", "conversationId": "c-1",
                               "cwd": str(self.repo), "invocationNum": 0, "lastUserInput": "continue"})
        self.assertIn("Project demo", first["injectSteps"][0]["systemMessage"]["systemMessage"])
        # invocationNum == 1 (inside tool loop) stays silent ({})
        loop = self.agy_hook({"hookEventName": "PreInvocation", "conversationId": "c-1",
                              "cwd": str(self.repo), "invocationNum": 1, "lastUserInput": "continue"})
        self.assertEqual(loop, {})
        # Identical consecutive user prompt on next turn (invocationNum == 0) injects again!
        second_turn = self.agy_hook({"hookEventName": "PreInvocation", "conversationId": "c-1",
                                     "cwd": str(self.repo), "invocationNum": 0, "lastUserInput": "continue"})
        self.assertIn("Project demo", second_turn["injectSteps"][0]["systemMessage"]["systemMessage"])

        # Stop on USER_CANCELED / ERROR / MAX_INVOCATIONS never forces continuation
        for term in ("USER_CANCELED", "ERROR", "MAX_INVOCATIONS", "TERMINAL_STEP_TYPE"):
            res = self.agy_hook({"hookEventName": "Stop", "conversationId": "c-1", "cwd": str(self.repo),
                                 "terminationReason": term, "continuationActive": False, "executionNum": 0})
            self.assertEqual(res, {}, term)

        # Stop on NO_TOOL_CALL without log -> decision="continue" ONCE
        cont = self.agy_hook({"hookEventName": "Stop", "conversationId": "c-1", "cwd": str(self.repo),
                              "terminationReason": "NO_TOOL_CALL", "continuationActive": False, "executionNum": 0})
        self.assertEqual(cont.get("decision"), "continue")

        # Second Stop even when Antigravity keeps continuationActive=False (P3 bug) -> {} via executionNum > 0 / stop_blocked
        second_stop = self.agy_hook({"hookEventName": "Stop", "conversationId": "c-1", "cwd": str(self.repo),
                                     "terminationReason": "NO_TOOL_CALL", "continuationActive": False, "executionNum": 1})
        self.assertEqual(second_stop, {})

        # New turn, now log as antigravity with ANTIGRAVITY_CONVERSATION_ID -> Stop allows cleanly
        self.agy_hook({"hookEventName": "PreInvocation", "conversationId": "c-1",
                       "cwd": str(self.repo), "invocationNum": 0, "lastUserInput": "finish"})
        env_agy = dict(os.environ, HOST_TAG="macmini", ANTIGRAVITY_AGENT="1", ANTIGRAVITY_CONVERSATION_ID="c-1")
        env_agy.pop("THREAD_HANDOFF_AGENT", None)
        proc = subprocess.run([PY, str(SCRIPTS / "thread.py"), "log", th.id], input="- logged from agy\n",
                              text=True, capture_output=True, cwd=str(self.repo), env=env_agy)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        done = self.agy_hook({"hookEventName": "Stop", "conversationId": "c-1", "cwd": str(self.repo),
                              "terminationReason": "NO_TOOL_CALL", "continuationActive": False, "executionNum": 0})
        self.assertEqual(done, {})

    def test_concurrent_chats_do_not_satisfy_or_hijack_each_other(self):
        th_a = self.store().new_thread("Thread A", "thread-a", "macmini", "antigravity")
        th_b = self.store().new_thread("Thread B", "thread-b", "macmini", "antigravity")
        # Bind chat A -> th_a and chat B -> th_b
        cache = Path(os.environ["XDG_CACHE_HOME"]) / "thread-handoff"
        cache.mkdir(parents=True, exist_ok=True)
        (cache / "chat-a.thread").write_text(th_a.id, encoding="utf-8")
        (cache / "chat-b.thread").write_text(th_b.id, encoding="utf-8")
        time.sleep(1.1)
        self.agy_hook({"hookEventName": "PreInvocation", "conversationId": "chat-a",
                       "cwd": str(self.repo), "invocationNum": 0, "lastUserInput": "work A"})
        self.agy_hook({"hookEventName": "PreInvocation", "conversationId": "chat-b",
                       "cwd": str(self.repo), "invocationNum": 0, "lastUserInput": "work B"})
        # Only chat A logs to th_a
        env_a = dict(os.environ, HOST_TAG="macmini", ANTIGRAVITY_AGENT="1", ANTIGRAVITY_CONVERSATION_ID="chat-a")
        env_a.pop("THREAD_HANDOFF_AGENT", None)
        subprocess.run([PY, str(SCRIPTS / "thread.py"), "log", th_a.id], input="- chat A work\n",
                       text=True, capture_output=True, cwd=str(self.repo), env=env_a, check=True)
        # Chat A passes Stop; Chat B is STILL gated and keeps its own binding to th_b!
        self.assertEqual(self.agy_hook({"hookEventName": "Stop", "conversationId": "chat-a", "cwd": str(self.repo),
                                        "terminationReason": "NO_TOOL_CALL", "continuationActive": False, "executionNum": 0}), {})
        stop_b = self.agy_hook({"hookEventName": "Stop", "conversationId": "chat-b", "cwd": str(self.repo),
                                "terminationReason": "NO_TOOL_CALL", "continuationActive": False, "executionNum": 0})
        self.assertEqual(stop_b.get("decision"), "continue")
        self.assertIn(th_b.id, stop_b.get("reason", ""))
        self.assertEqual((cache / "chat-b.thread").read_text(encoding="utf-8").strip(), th_b.id)


if __name__ == "__main__":
    unittest.main()
