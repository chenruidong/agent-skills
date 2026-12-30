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
        os.environ.update({"DROPBOX_ROOT": str(self.root), "HOST_TAG": "workstation", "HOME": str(self.tmp / "home"),
                           "USERPROFILE": str(self.tmp / "home"),   # Path.home() on Windows
                           "XDG_CACHE_HOME": str(self.tmp / "cache"), "THREAD_HANDOFF_AGENT": "claude-code"})
        for k in ("THREAD_PROJECT", "THREAD_STORE_ROOT", "THREAD_DEFAULT_PROJECT", "THREAD_HOST_TAG",
                  *(k for _, keys in ts.SESSION_FAMILIES for k in keys)):      # the chat running these tests
            os.environ.pop(k, None)
        (self.tmp / "home").mkdir()

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.env_backup)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def store(self):
        return ts.resolve_store(self.repo, os.environ["HOST_TAG"])

    def cli(self, *args, stdin=None, host="workstation", cwd=None, check=True):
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
            ts.resolve_store(elsewhere, "workstation")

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
        self.assertEqual(ts.resolve_store(folder, "workstation").project, "demo")
        os.environ["THREAD_PROJECT"] = "demo"
        self.assertEqual(ts.resolve_store(self.tmp, "workstation").via, "env")

    def test_legacy_dir_in_non_repo_refused(self):
        folder = self.root / "oldstore"
        (folder / ".threads").mkdir(parents=True)
        with self.assertRaises(ts.StoreError):
            ts.resolve_store(folder, "workstation")

    def test_host_tag_required_for_writes(self):
        os.environ.pop("HOST_TAG")
        with self.assertRaises(ts.StoreError):
            ts.host_tag(required=True)
        p = self.cli("new", "x", check=False, host="")
        self.assertNotEqual(p.returncode, 0)


class TestEntries(Base):
    def test_cross_host_same_second_no_collision(self):
        th = self.store().new_thread("T", "t", "workstation", "claude-code")
        a = th.write_entry("log", "### 2026-10-02 10:00 EDT · claude-code · m · `main`@`abc`\n- a\n", "workstation", "claude-code")
        b = th.write_entry("log", "### 2026-10-02 10:00 EDT · codex · i · `main`@`abc`\n- b\n", "imac", "codex")
        c = th.write_entry("log", "### 2026-10-02 10:00 EDT · claude-code · m · `main`@`abc`\n- c\n", "workstation", "claude-code")
        self.assertEqual(len({a, b, c}), 3)
        self.assertTrue(all(ts.ENTRY_RE.match(p.name) for p in (a, b, c)))
        with self.assertRaises(FileExistsError):
            ts.publish(a, "overwrite attempt")
        self.assertIn("- a", a.read_text())
        self.assertFalse([n for n in os.listdir(th.path / "entries") if n.startswith(".partial")])

    def test_conflicted_and_zero_byte_skipped(self):
        th = self.store().new_thread("T", "t", "workstation", "claude-code")
        good = th.write_entry("log", "### 2026-10-02 10:00 EDT · claude-code · m · `main`@`abc`\n- real\n", "workstation", "claude-code")
        (th.path / "entries" / (good.stem + " (Alice's conflicted copy 2026-10-02).md")).write_text("- bogus\n")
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
        self.assertEqual(hosts, {"workstation", "imac"})
        self.cli("status", tid, "parked", host="imac")
        self.assertEqual(self.store().find(tid).view()["status"], "parked")

    def test_handoff_publish_and_wait(self):
        th = self.store().new_thread("H", "h", "workstation", "claude-code")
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
        st = ts.resolve_store(data, "workstation")
        self.assertEqual((st.project, st.via), ("demo", "path"))
        ts.make_link(data.parent, self.repo / "output")             # clone/output -> projects/demo/data/output
        self.assertEqual(ts.resolve_store(self.repo / "output", "workstation").project, "demo")

    def test_marker_beats_path_and_missing_store_is_not_inferred(self):
        (self.root / "projects" / "other" / "threads").mkdir(parents=True)
        data = self.root / "projects" / "demo" / "data"
        data.mkdir(parents=True)
        (data / ".threads-project").write_text("other\n")
        self.assertEqual(ts.resolve_store(data, "workstation").project, "other")
        nostore = self.root / "projects" / "nostore" / "data"
        nostore.mkdir(parents=True)
        self.assertIsNone(ts.resolve_store(nostore, "workstation"))

    def test_fallback_scratch(self):
        task = self.folder("icloud", "Codex", "2026-10-04", "task", "electro")
        self.assertIsNone(ts.resolve_store(task, "workstation"))        # no projects/scratch yet: stay quiet, never raise
        self.scratch()
        st = ts.resolve_store(task, "workstation")
        self.assertEqual((st.project, st.via), ("scratch", "fallback"))
        self.assertEqual(self.store().project, "demo")              # a linked clone still wins
        os.environ["THREAD_DEFAULT_PROJECT"] = "demo"
        self.assertEqual(ts.resolve_store(task, "workstation").via, "default")   # a configured default beats the fallback

    def test_bind(self):
        self.scratch()
        task = self.folder("icloud", "task")
        self.assertEqual(self.cli("bind", "demo", cwd=task).returncode, 0)
        self.assertEqual((ts.resolve_store(task, "workstation").project, ts.resolve_store(task, "workstation").via), ("demo", "marker"))
        self.assertEqual(self.cli("bind", "demo", cwd=task).returncode, 0)              # idempotent
        self.assertNotEqual(self.cli("bind", "scratch", cwd=task, check=False).returncode, 0)   # needs --rebind
        self.assertEqual(self.cli("bind", "scratch", "--rebind", cwd=task).returncode, 0)
        self.assertEqual(ts.resolve_store(task, "workstation").project, "scratch")
        for bad in ("nope", "../demo"):
            self.assertNotEqual(self.cli("bind", bad, cwd=self.folder("other"), check=False).returncode, 0)
        self.assertNotEqual(self.cli("bind", "demo", cwd=self.repo, check=False).returncode, 0)   # clones use `link`
        inside = self.root / "projects" / "demo" / "data"
        inside.mkdir(parents=True)
        self.assertNotEqual(self.cli("bind", "demo", cwd=inside, check=False).returncode, 0)


class TestRepoProjects(Base):
    """v2.5: every repo in ~/code has its own project; anything that is not a repo goes to `scratch`. A marker in
    ~/code (made by `bind` on workstation, 2026-12) had sent every unlinked repo there to analysis_imitation."""

    def setUp(self):
        super().setUp()
        self.code = self.tmp / "home" / "code"
        self.code.mkdir()
        for p in ("scratch", "electro_gui"):
            (self.root / "projects" / p / "threads").mkdir(parents=True)

    def clone(self, folder, url=None, parent=None):
        d = (parent or self.code) / folder
        subprocess.run(["git", "init", "-q", str(d)], check=True)
        if url:
            subprocess.run(["git", "-C", str(d), "remote", "add", "origin", url], check=True)
        return d

    def where(self, folder):
        st = ts.resolve_store(folder, "workstation")
        return st.project, st.via

    def hook(self, event, cwd, session="s1"):
        data = {"hook_event_name": event, "session_id": session, "cwd": str(cwd)}
        p = subprocess.run([PY, str(SCRIPTS / "thread_hook.py")], input=json.dumps(data), text=True,
                           capture_output=True, env=dict(os.environ))
        return json.loads(p.stdout) if p.stdout.strip() else {}

    def test_marker_in_code_root_or_home_is_ignored(self):
        repo = self.clone("reader", "git@github.com:me/phantastic-reader.git")
        plain = self.code / "talk"
        plain.mkdir()
        for d in (self.code, self.code.parent, self.root):
            (d / ".threads-project").write_text("demo\n")
        self.assertEqual(self.where(repo), ("phantastic-reader", "repo"))
        for d in (self.code, plain, self.code.parent):
            self.assertEqual(self.where(d), ("scratch", "fallback"))
        self.assertIn("ignored:", self.cli("where", cwd=self.code).stdout)

    def test_bind_refuses_folders_holding_many_projects(self):
        for d in (self.code, self.code.parent, self.root, self.root / "projects"):
            p = self.cli("bind", "demo", cwd=d, check=False)
            self.assertNotEqual(p.returncode, 0, d)
            self.assertFalse((d / ".threads-project").exists())

    def test_first_thread_creates_project_and_links_clone(self):
        a = self.clone("phantastic", "git@github.com:me/phantastic-reader.git")
        b = self.clone("phantastic-homebrew", "https://github.com/me/phantastic-reader")
        store = self.root / "projects" / "phantastic-reader" / "threads"
        self.cli("where", cwd=a)
        self.hook("UserPromptSubmit", a)
        self.assertFalse(store.parent.exists())                      # looking never creates a project
        self.cli("new", "First", cwd=a)
        self.assertEqual(self.where(a), ("phantastic-reader", "link"))
        self.assertIn("/.threads", (a / ".git" / "info" / "exclude").read_text().splitlines())
        self.assertEqual(subprocess.run(["git", "-C", str(a), "status", "--porcelain"], capture_output=True,
                                        text=True).stdout, "")
        self.assertEqual(self.where(b), ("phantastic-reader", "repo"))   # another clone of the same repo
        self.assertEqual(len(ts.resolve_store(b, "workstation").thread_dirs()), 1)

    def test_names(self):
        for folder, url, want in (("local-only", None, "local-only"), ("my app", None, "my-app"),
                                  ("x1", "/srv/git/tool.git/", "tool"), ("x2", str(self.tmp / "src" / ".git"), "src"),
                                  ("x3", "ssh://git@host:22/me/site.github.io.git", "site.github.io"),
                                  ("electrogui", "git@github.com:me/electrogui.git", "electro_gui")):
            self.assertEqual(self.where(self.clone(folder, url)), (want, "repo"), folder)

    def test_worktree_uses_main_repo(self):
        repo = self.clone("tool")
        git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.com"]
        subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "x"], check=True)
        wt = self.code / "tool.fix"
        subprocess.run([*git, "worktree", "add", "-q", str(wt)], check=True, capture_output=True)
        self.assertEqual(self.where(wt), ("tool", "repo"))
        self.cli("new", "From a worktree", cwd=wt)
        self.assertTrue(ts.is_link(repo / ".threads"))
        self.assertFalse((wt / ".threads").exists())
        self.assertEqual(self.where(wt), ("tool", "link"))

    def test_marker_inside_repo_and_bound_task_folder(self):
        repo = self.clone("tool")
        (repo / "sub").mkdir()
        (repo / "sub" / ".threads-project").write_text("demo\n")
        self.assertEqual(self.where(repo / "sub"), ("demo", "marker"))
        task = self.tmp / "task"
        task.mkdir()
        (task / ".threads-project").write_text("demo\n")
        self.assertEqual(self.where(self.clone("other", parent=task)), ("demo", "marker"))

    def test_repo_outside_code_never_creates_a_project(self):
        self.assertEqual(self.where(self.clone("throwaway", parent=self.tmp / "t")), ("scratch", "fallback"))
        self.assertEqual(self.where(self.clone("eg", "git@github.com:me/electrogui.git", self.tmp / "t")),
                         ("electro_gui", "repo"))

    def test_default_project_host_never_creates_a_project(self):       # HPC: its sync refuses unknown projects
        os.environ["THREAD_DEFAULT_PROJECT"] = "demo"
        self.assertEqual(self.where(self.clone("tool")), ("demo", "default"))
        self.assertEqual(self.where(self.clone("electro-gui")), ("electro_gui", "repo"))

    def test_chat_in_code_root_logs_to_the_repo_it_works_on(self):
        repo = self.clone("tool")
        ctx = self.hook("UserPromptSubmit", self.code)["hookSpecificOutput"]["additionalContext"]
        self.assertIn("--root <repo> new", ctx)
        os.environ["CLAUDE_CODE_SESSION_ID"] = "s1"
        out = self.cli("--root", str(repo), "new", "Fix tool", cwd=self.code).stdout
        tid = next(l.split(": ", 1)[1] for l in out.splitlines() if l.startswith("created thread"))
        self.assertEqual(self.hook("Stop", self.code), {})
        time.sleep(3.2)                                               # clear of the hook's 2 s grace window
        ctx = self.hook("UserPromptSubmit", self.code)["hookSpecificOutput"]["additionalContext"]
        self.assertIn(f"{tid} (project tool)", ctx)
        self.assertEqual(self.hook("Stop", self.code).get("decision"), "block")
        self.cli("log", tid, stdin="- did it\n", cwd=self.code)       # found by id, though ~/code means scratch
        self.assertEqual(self.hook("Stop", self.code), {})
        self.assertEqual(ts.resolve_store(self.code, "workstation").thread_dirs(), [])

    def test_find_other_project_needs_full_id_and_never_leaves_personal(self):
        th = self.store().new_thread("G", "g", "workstation", "claude-code")
        scratch = ts.resolve_store(self.code, "workstation")
        self.assertEqual(ts.find_thread(scratch, th.id)[0].project, "demo")
        personal = ts.Store(self.tmp / "p" / ".threads", "p", "icloud-local", local_only=True)
        for st, ref in ((scratch, "workstation-g"), (scratch, "../demo"), (personal, th.id)):
            with self.assertRaises(ts.StoreError):
                ts.find_thread(st, ref)
        shutil.copytree(th.path, scratch.path.parent.parent / "electro_gui" / "threads" / th.id)
        with self.assertRaises(ts.StoreError):                        # same id in two projects: never guess
            ts.find_thread(scratch, th.id)


class TestSessionBinding(Base):
    """v2.5: a chat is bound only to a thread it published to itself. The Stop hook used to take the newest entry
    in the project from any chat on the machine (seen on imac: a Codex job bound to a Claude chat's thread)."""

    def setUp(self):
        super().setUp()
        (self.root / "projects" / "scratch" / "threads").mkdir(parents=True)
        self.plain = self.tmp / "plain"
        self.plain.mkdir()

    def run_as(self, env, *cmd, stdin):
        p = subprocess.run([PY, *map(str, cmd)], input=stdin, text=True, capture_output=True, cwd=str(self.cwd),
                           env=dict(os.environ, **env))
        self.assertEqual(p.returncode, 0, p.stderr)
        return p.stdout

    def hook(self, event, sid, env):
        out = self.run_as(env, SCRIPTS / "thread_hook.py", stdin=json.dumps(
            {"hook_event_name": event, "session_id": sid, "cwd": str(self.cwd)}))
        return json.loads(out) if out.strip() else {}

    def new(self, env, title):
        out = self.run_as(env, SCRIPTS / "thread.py", "new", title, stdin="")
        return next(l.split(": ", 1)[1] for l in out.splitlines() if l.startswith("created thread"))

    def bound(self, sid):
        f = self.tmp / "cache" / "thread-handoff" / f"{sid}.thread"
        return f.read_text().strip() if f.exists() else ""

    A, B = {"CLAUDE_CODE_SESSION_ID": "chat-a"}, {"CLAUDE_CODE_SESSION_ID": "chat-b"}

    def test_new_chat_does_not_take_another_chats_thread(self):
        for cwd, gate in ((self.repo, "block"), (self.plain, None)):
            with self.subTest(cwd=cwd.name):
                self.cwd = cwd
                self.hook("UserPromptSubmit", "chat-b", self.B)
                self.new(self.A, "Work of A")
                self.assertEqual(self.hook("Stop", "chat-b", self.B).get("decision"), gate)
                self.assertEqual(self.bound("chat-b"), "")
        self.cwd = self.repo
        own = self.new(self.B, "Work of B")
        self.new(self.A, "More work of A")
        self.assertEqual(self.hook("Stop", "chat-b", self.B), {})
        self.assertEqual(self.bound("chat-b"), own)

    def test_entry_of_another_chat_in_the_same_thread_does_not_count(self):
        self.cwd = self.repo
        self.hook("UserPromptSubmit", "chat-b", self.B)
        tid = self.new(self.B, "Shared thread")
        self.assertEqual(self.hook("Stop", "chat-b", self.B), {})
        time.sleep(3.2)                                               # clear of the hook's 2 s grace window
        self.hook("UserPromptSubmit", "chat-b", self.B)
        self.run_as(self.A, SCRIPTS / "thread.py", "log", tid, stdin="- by A\n")
        self.assertEqual(self.hook("Stop", "chat-b", self.B).get("decision"), "block")

    def test_agent_launched_by_another_agent(self):
        self.cwd = self.repo
        inner = dict(self.A, CODEX_THREAD_ID="job-x")                 # Codex started by Claude inherits its id
        self.hook("UserPromptSubmit", "chat-a", self.A)
        own = self.new(self.A, "Outer work")
        self.hook("UserPromptSubmit", "job-x", inner)
        job = self.new(inner, "Inner work")
        self.assertEqual(self.hook("Stop", "job-x", inner), {})
        self.assertEqual(self.hook("Stop", "chat-a", self.A), {})
        self.assertEqual((self.bound("job-x"), self.bound("chat-a")), (job, own))

    def test_entry_without_a_chat_id(self):
        self.cwd = self.repo
        self.hook("UserPromptSubmit", "chat-b", {})
        self.hook("UserPromptSubmit", "chat-a", self.A)
        tid = self.new({}, "Written by a client that exports no id")
        self.assertEqual(self.hook("Stop", "chat-a", self.A).get("decision"), "block")   # A's own would carry its id
        self.assertEqual(self.hook("Stop", "chat-b", {}), {})         # such a client itself still passes
        self.assertEqual(self.bound("chat-b"), tid)


class TestStopGate(Base):
    def hook(self, event, session="s1", stop_active=False, cwd=None):
        data = {"hook_event_name": event, "session_id": session, "cwd": str(cwd or self.repo), "stop_hook_active": stop_active}
        p = subprocess.run([PY, str(SCRIPTS / "thread_hook.py")], input=json.dumps(data), text=True,
                           capture_output=True, env=dict(os.environ))
        return json.loads(p.stdout) if p.stdout.strip() else {}

    def test_gate_blocks_then_passes(self):
        th = self.store().new_thread("G", "g", "workstation", "claude-code")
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
        th = ts.resolve_store(task, "workstation").new_thread("T", "t", "workstation", "claude-code")
        self.cli("log", th.id, stdin="- first\n", cwd=task)
        self.assertEqual(self.hook("Stop", cwd=task), {})            # entry found: session is now bound to the thread
        time.sleep(3.2)                                              # clear of the hook's 2 s grace window (timestamps truncate to seconds)
        self.hook("UserPromptSubmit", cwd=task)
        self.assertEqual(self.hook("Stop", cwd=task).get("decision"), "block")   # next turn without an entry is gated

    def test_other_hosts_entry_does_not_satisfy_gate(self):
        th = self.store().new_thread("G", "g", "workstation", "claude-code")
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
        th = self.store().new_thread("AGY", "agy", "workstation", "antigravity")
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
        env_agy = dict(os.environ, HOST_TAG="workstation", ANTIGRAVITY_AGENT="1", ANTIGRAVITY_CONVERSATION_ID="c-1")
        env_agy.pop("THREAD_HANDOFF_AGENT", None)
        proc = subprocess.run([PY, str(SCRIPTS / "thread.py"), "log", th.id], input="- logged from agy\n",
                              text=True, capture_output=True, cwd=str(self.repo), env=env_agy)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        done = self.agy_hook({"hookEventName": "Stop", "conversationId": "c-1", "cwd": str(self.repo),
                              "terminationReason": "NO_TOOL_CALL", "continuationActive": False, "executionNum": 0})
        self.assertEqual(done, {})

    def test_concurrent_chats_do_not_satisfy_or_hijack_each_other(self):
        th_a = self.store().new_thread("Thread A", "thread-a", "workstation", "antigravity")
        th_b = self.store().new_thread("Thread B", "thread-b", "workstation", "antigravity")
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
        env_a = dict(os.environ, HOST_TAG="workstation", ANTIGRAVITY_AGENT="1", ANTIGRAVITY_CONVERSATION_ID="chat-a")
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
