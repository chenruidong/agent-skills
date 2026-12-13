"""Tests for updateapps.py.  Run:  python3 -m unittest discover -s tests   (from the skill folder).

Pure verdicts are table-tested.  The pull/needs/update paths run against scratch git repositories (a bare
"origin", the app's checkout, a second clone that pushes) through the real code_sync.py, with
CODE_SYNC_CONFIG pointed at a scratch file so no real checkout or registry is touched.
"""
import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

SCRATCH_CONFIG = tempfile.mkdtemp(prefix="update-apps-config-")
os.environ["CODE_SYNC_CONFIG"] = os.path.join(SCRATCH_CONFIG, "repos.json")
os.environ["UPDATE_APPS_RECENT_MINUTES"] = "0"  # tests that exercise the recent-restart guard turn it on
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import updateapps as ua  # noqa: E402


def git(cwd, *args):
    done = subprocess.run(["git", "-C", str(cwd)] + list(args), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                          universal_newlines=True, env=dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t",
                                                            GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t"))
    if done.returncode:
        raise AssertionError("git %s: %s" % (" ".join(args), done.stdout))
    return done.stdout.strip()


def iso_now():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


class Facts(unittest.TestCase):
    def facts(self, **kw):
        base = {"branch": "main", "upstream": "origin/main", "ahead": 0, "behind": 2, "changes": [], "owner": None,
                "local_only": False, "cluster": False}
        base.update(kw)
        return base

    def test_pull_table(self):
        rows = [
            (self.facts(), "main", [], ("pull", "2 behind: fast-forward")),
            (self.facts(behind=0), "main", [], ("current", "up to date")),
            (self.facts(behind=0, changes=["M a"]), "main", [], ("current", "up to date (1 uncommitted)")),
            (self.facts(behind=0, ahead=3), "main", [], ("current", "ahead of origin/main by 3, nothing to pull")),
            (self.facts(ahead=1), "main", [], ("skip", "diverged: 1 ahead, 2 behind")),
            (self.facts(changes=["M a", "?? b"]), "main", [], ("skip", "2 behind, but 2 uncommitted files: left alone")),
            (self.facts(branch="task/x", upstream="origin/task/x"), "main", [], ("skip", "on task/x, not main: not switched")),
            (self.facts(upstream="origin/other"), "main", [], ("skip", "tracks origin/other, expected origin/main")),
            (self.facts(upstream=None), "main", [], ("skip", "tracks nothing, expected origin/main")),
            (self.facts(owner={"owner": "codex-1"}), "main", [], ("skip", "2 behind, but owned by codex-1 (work in progress)")),
        ]
        for facts, default, busy, want in rows:
            self.assertEqual(ua.decide_pull(facts, default, busy), want, facts)
        action, reason = ua.decide_pull(self.facts(), "main", ["zsh (pid 5)"])
        self.assertEqual(action, "skip")
        self.assertIn("in use by zsh (pid 5)", reason)
        self.assertEqual(ua.decide_pull(self.facts(local_only=True), "main", [])[0], "skip")
        self.assertIn("iCloud", ua.decide_pull(self.facts(local_only=True), "main", [])[1])
        self.assertEqual(ua.decide_pull(self.facts(), None, [])[0], "skip")
        self.assertEqual(ua.decide_pull(self.facts(cluster=True), "main", [])[0], "skip")

    def test_recent_restart_holds_pull_and_restart(self):
        action, reason = ua.decide_pull(self.facts(), "main", [], recent=3.4)
        self.assertEqual(action, "skip")
        self.assertIn("(re)started 3 min ago", reason)
        self.assertEqual(ua.decide_pull(self.facts(behind=0), "main", [], recent=3.4)[0], "current")  # nothing to pull
        verdict, reason = ua.decide_needs(self.info(recent=2.0))
        self.assertEqual(verdict, "wait", reason)
        # a copy, a dirty checkout and a missing LaunchAgent are reported as themselves, not as 'wait'
        self.assertEqual(ua.decide_needs(self.info(recent=2.0, runs_from=False))[0], "deploy")
        self.assertEqual(ua.decide_needs(self.info(recent=2.0, dirty=1))[0], "hold")
        self.assertEqual(ua.decide_needs(self.info(recent=2.0, label=None))[0], "manual-restart")
        self.assertEqual(ua.decide_needs(self.info(recent=2.0, same=True))[0], "current")

    def test_classify_files(self):
        docs, deps, code = ua.classify_files([
            "README.md", "docs/a.txt", "tests/test_x.py", "pkg/tests/y.py", "AGENTS.md", ".gitignore",
            ".update-apps.json", "pyproject.toml", "requirements-dev.txt", "web/package.json", "package-lock.json",
            "pkg/server.py", "web/app.js", "notes.txt", "server.mjs"])
        self.assertEqual(sorted(docs), sorted(["README.md", "docs/a.txt", "tests/test_x.py", "pkg/tests/y.py", "AGENTS.md", ".gitignore",
                                               ".update-apps.json"]))
        self.assertEqual(sorted(deps), sorted(["pyproject.toml", "requirements-dev.txt", "web/package.json", "package-lock.json"]))
        self.assertEqual(sorted(code), sorted(["pkg/server.py", "web/app.js", "notes.txt", "server.mjs"]))

    def info(self, **kw):
        base = {"running": True, "same": False, "unknown_base": False, "runs_from": True, "cwd": "~/x",
                "label": "com.x", "dirty": 0, "docs": [], "deps": [], "code": ["a.py"]}
        base.update(kw)
        return base

    def test_needs_table(self):
        rows = [
            (self.info(running=False), "not-running"),
            (self.info(same=True), "current"),
            (self.info(code=[], docs=["README.md"]), "none"),
            (self.info(), "restart"),
            (self.info(deps=["pyproject.toml"]), "deps"),
            (self.info(runs_from=False, cwd="~/Library/x/web-releases/1"), "deploy"),
            (self.info(dirty=3), "hold"),
            (self.info(label=None), "manual-restart"),
            (self.info(code=[], unknown_base=True), "restart"),
        ]
        for info, want in rows:
            self.assertEqual(ua.decide_needs(info)[0], want, info)
        # a copy outranks a dirty checkout: the checkout is not what runs
        self.assertEqual(ua.decide_needs(self.info(runs_from=False, dirty=40))[0], "deploy")

    def test_needs_with_code_of_other_checkouts(self):
        changed = ["lib/pkg/a.py", "lib/pkg/b.py"]
        verdict, reason = ua.decide_needs(self.info(same=True, code=[], watched=changed))
        self.assertEqual(verdict, "restart", reason)
        self.assertIn("2 files of lib, which it also runs, changed since it started (lib/pkg/a.py, lib/pkg/b.py)", reason)
        self.assertNotIn("code/dependency", reason)
        verdict, reason = ua.decide_needs(self.info(watched=["lib/pkg/a.py"]))
        self.assertEqual(verdict, "restart")
        self.assertIn("1 code/dependency file changed since it started; 1 file of lib", reason)
        # only its own docs changed, but another checkout's code did: still a restart, not 'none'
        self.assertEqual(ua.decide_needs(self.info(code=[], docs=["README.md"], watched=["lib/a.py"]))[0], "restart")
        # a started-before-the-code app that is current by commit time still restarts for the other checkout
        self.assertEqual(ua.decide_needs(self.info(same=True, unknown_base=True, code=[], watched=["lib/a.py"]))[0], "restart")
        verdict, reason = ua.decide_needs(self.info(same=True, code=[], watched=["lib/a.py"], watched_dirty=1))
        self.assertEqual(verdict, "hold", reason)
        self.assertIn("code it also runs has 1 file edited since it started and not committed", reason)
        self.assertEqual(ua.decide_needs(self.info(same=True, code=[], watched=[], watched_dirty=0))[0], "current")
        self.assertEqual(ua.decide_needs(self.info(same=True, code=[], watched=["x/a.py"], runs_from=False))[0], "deploy")
        self.assertEqual(ua.decide_needs(self.info(same=True, code=[], watched=["x/a.py"], label=None))[0], "manual-restart")
        many = ua.decide_needs(self.info(same=True, code=[], watched=["a/1.py", "a/2.py", "b/3.py", "b/4.py"]))[1]
        self.assertIn("4 files of a and b", many)
        self.assertIn(", …)", many)

    def test_porcelain_paths(self):
        out = " M pkg/a.py\0?? pkg/new.py\0R  pkg/to.py\0pkg/from.py\0 D pkg/gone.py\0"
        self.assertEqual(ua.porcelain_paths(out), ["pkg/a.py", "pkg/new.py", "pkg/to.py", "pkg/gone.py"])
        self.assertEqual(ua.porcelain_paths(""), [])

    def test_watch_declaration_is_read_and_never_raises(self):
        tmp = Path(os.path.realpath(tempfile.mkdtemp(prefix="update-apps-watch-")))
        self.addCleanup(shutil.rmtree, str(tmp), True)
        app, lib = tmp / "app", tmp / "lib"
        app.mkdir()
        self.assertEqual(ua.watched(str(app)), ([], []))  # no declaration: nothing watched, nothing said
        subprocess.check_call(["git", "init", "-q", str(lib)])
        (lib / "sub").mkdir()
        decl = app / ua.WATCH_FILE
        decl.write_text(json.dumps({"also_runs": [
            {"repo": "../lib", "paths": ["pkg/*.py"]},
            {"repo": "../missing", "paths": ["x/*.py"]},
            {"repo": str(lib / "sub"), "paths": ["*.py"]},  # inside a checkout, not one
            {"repo": "../lib"},
            "nonsense",
            {"repo": ["../moved", "~/no-such-checkout-here", "../lib"], "paths": ["*.py"]},  # first present wins
            {"repo": ["../gone", "../also-gone"], "paths": ["*.py"]},
            {"repo": [], "paths": ["*.py"]}]}))
        entries, notes = ua.watched(str(app))
        self.assertEqual(entries, [{"name": "lib", "repo": str(lib), "paths": ["pkg/*.py"]},
                                   {"name": "lib", "repo": str(lib), "paths": ["*.py"]}])
        self.assertEqual(len(notes), 6, notes)
        self.assertIn("../gone (%s) or ../also-gone (%s) are not git checkouts on this Mac: their changes are not"
                      % (tmp / "gone", tmp / "also-gone"), notes[4])
        self.assertIn('needs "repo"', notes[5])
        self.assertIn("../missing (%s) is not a git checkout on this Mac" % (tmp / "missing"), notes[0])
        self.assertIn('needs "repo" and a list of "paths"', notes[2])
        for text in ("{not json", "[1, 2]", '{"also_runs": {"repo": "x"}}'):
            decl.write_text(text)
            entries, notes = ua.watched(str(app))
            self.assertEqual(entries, [])
            self.assertEqual(len(notes), 1, text)
            self.assertIn("other checkouts are not watched", notes[0])

    def test_code_in_root(self):
        root = "/Users/alice/Projects/map-sync"
        copy = ("/usr/bin/python3 /Users/alice/Library/Application Support/ExampleApp/releases/1/server.py "
                "--port 8765 --reports-dir %s/daily_tracks" % root)
        self.assertFalse(ua.code_in_root(copy, root))
        self.assertTrue(ua.code_in_root("/opt/homebrew/bin/node /Users/alice/code/n/server.mjs", "/Users/alice/code/n"))
        self.assertTrue(ua.code_in_root("/Users/alice/code/n/.venv/bin/python -m app", "/Users/alice/code/n"))
        self.assertFalse(ua.code_in_root("/usr/bin/python3 -m http.server --directory /Users/alice/code/n/site", "/Users/alice/code/n"))


class Schedule(unittest.TestCase):
    def test_plist_runs_update_daily_without_running_at_load(self):
        plist = ua.build_plist("/usr/bin/python3", "/h/.agents/skills/update-apps/scripts/updateapps.py", 2, 0, "/h/Logs/u.log")
        self.assertEqual(plist["Label"], "com.ruidong.update-apps")
        self.assertEqual(plist["ProgramArguments"], ["/usr/bin/python3", "/h/.agents/skills/update-apps/scripts/updateapps.py", "update"])
        self.assertEqual(plist["StartCalendarInterval"], {"Hour": 2, "Minute": 0})
        self.assertFalse(plist["RunAtLoad"], "bootstrapping the job must not run an update")
        self.assertNotIn("KeepAlive", plist)
        self.assertEqual(plist["StandardOutPath"], "/h/Logs/u.log")
        self.assertEqual(plist["StandardErrorPath"], "/h/Logs/u.log")
        self.assertEqual(plist["EnvironmentVariables"]["UPDATE_APPS_SCHEDULED"], "1")
        self.assertIn("/usr/sbin", plist["EnvironmentVariables"]["PATH"])  # lsof
        import plistlib
        self.assertEqual(plistlib.loads(plistlib.dumps(plist)), plist)

    def test_next_run(self):
        import datetime
        at = lambda *a: datetime.datetime(2026, 10, *a)  # noqa: E731
        self.assertEqual(ua.next_run(2, 0, at(17, 16, 30)), at(18, 2, 0))
        self.assertEqual(ua.next_run(2, 0, at(18, 1, 59)), at(18, 2, 0))
        self.assertEqual(ua.next_run(2, 0, at(18, 2, 0)), at(19, 2, 0))
        self.assertEqual(ua.next_run(2, 30, at(18, 2, 10)), at(18, 2, 30))

    def test_last_shows_only_the_latest_block(self):
        tmp = Path(tempfile.mkdtemp(prefix="update-apps-log-"))
        self.addCleanup(shutil.rmtree, str(tmp), True)
        log = tmp / "update-apps.log"
        log.write_text("== update-apps 2026-10-16 02:00:01 -0400 (scheduled)\nold run\n== finished 02:00:09, exit 0\n"
                       "== update-apps 2026-10-17 02:00:02 -0400 (scheduled)\nnew run\n")
        buf = io.StringIO()
        with unittest.mock.patch.object(ua, "schedule_paths", lambda: (tmp / "x.plist", log)), contextlib.redirect_stdout(buf):
            self.assertEqual(ua.cmd_last(None), 0)
        out = buf.getvalue()
        self.assertIn("new run", out)
        self.assertNotIn("old run", out)
        self.assertIn("no 'finished' line", out)
        log.unlink()
        with unittest.mock.patch.object(ua, "schedule_paths", lambda: (tmp / "x.plist", log)), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(ua.cmd_last(None), 1)

    def test_install_validates_the_time(self):
        args = type("A", (), {"action": "install", "hour": 25, "minute": 0, "python": None})()
        with self.assertRaises(ua.Fatal):
            ua.cmd_schedule(args)


class Repos(unittest.TestCase):
    """origin.git <- work (the app's checkout, on main) and dev (pushes new commits)."""

    def setUp(self):
        self.tmp = Path(os.path.realpath(tempfile.mkdtemp(prefix="update-apps-test-")))
        self.addCleanup(shutil.rmtree, str(self.tmp), True)
        self.addCleanup(lambda: Path(os.environ["CODE_SYNC_CONFIG"]).exists() and Path(os.environ["CODE_SYNC_CONFIG"]).unlink())
        subprocess.check_call(["git", "init", "-q", "--bare", "-b", "main", str(self.tmp / "origin.git")])
        self.dev = self.tmp / "dev"
        subprocess.check_call(["git", "clone", "-q", str(self.tmp / "origin.git"), str(self.dev)], stderr=subprocess.DEVNULL)
        git(self.dev, "checkout", "-q", "-b", "main")
        (self.dev / "app.py").write_text("print('v1')\n")
        (self.dev / "README.md").write_text("v1\n")
        git(self.dev, "add", "-A")
        git(self.dev, "commit", "-q", "-m", "v1")
        git(self.dev, "push", "-q", "-u", "origin", "main")
        self.work = self.tmp / "work"
        subprocess.check_call(["git", "clone", "-q", str(self.tmp / "origin.git"), str(self.work)], stderr=subprocess.DEVNULL)
        self.work_head = git(self.work, "rev-parse", "HEAD")
        self.owner = "update-apps-test"

    def push(self, files, message="change"):
        for name, text in files.items():
            (self.dev / name).write_text(text)
        git(self.dev, "add", "-A")
        git(self.dev, "commit", "-q", "-m", message)
        git(self.dev, "push", "-q", "origin", "main")

    def app(self, started=None, cwd=None, running=True, label="com.test.app", pid=999999):
        entry = {"id": "demo", "name": "Demo", "registered": True,
                 "codebase": {"path": str(self.work), "git": True},
                 "launchd": {"label": label, "loaded": bool(label), "pid": pid if running else None, "program": "python3 -m demo"}}
        if running:
            entry["process"] = {"pid": pid, "cwd": cwd or str(self.work), "command": "python3 -m demo",
                                "started": started or iso_now()}
        return entry

    def record(self, app=None, **kw):
        apps = [app or self.app()]
        return ua.survey(apps, **kw)[0]

    # -- survey / pull
    def test_behind_clean_is_pulled_and_lease_released(self):
        self.push({"app.py": "print('v2')\n"})
        record = self.record()
        self.assertEqual(record["action"], "pull", record["reason"])
        ok, message, old, new = ua.pull_one(record, self.owner)
        self.assertTrue(ok, message)
        self.assertEqual(old, self.work_head)
        self.assertEqual(new, git(self.work, "rev-parse", "origin/main"))
        self.assertEqual(git(self.work, "rev-parse", "HEAD"), new)
        facts = ua.inspect(str(self.work))[0]
        self.assertIsNone(facts["owner"], "the code_sync lease must be given back")
        self.assertEqual(facts["behind"], 0)

    def test_up_to_date(self):
        self.assertEqual(self.record()["action"], "current")

    def test_dirty_ahead_diverged_and_branch_are_left_alone(self):
        self.push({"app.py": "print('v2')\n"})
        (self.work / "app.py").write_text("print('local edit')\n")
        self.assertEqual(self.record()["action"], "skip")
        self.assertIn("uncommitted", self.record()["reason"])
        git(self.work, "checkout", "-q", "--", "app.py")
        (self.work / "local.txt").write_text("x\n")
        git(self.work, "add", "local.txt")
        git(self.work, "commit", "-q", "-m", "local")
        self.assertIn("diverged", self.record()["reason"])
        git(self.work, "reset", "-q", "--hard", self.work_head)
        git(self.work, "checkout", "-q", "-b", "task/x")
        record = self.record()
        self.assertEqual(record["action"], "skip")
        self.assertIn("on task/x, not main", record["reason"])
        # none of the above moved anything
        self.assertEqual(git(self.work, "rev-parse", "HEAD"), self.work_head)

    def test_owned_checkout_is_not_pulled(self):
        # someone claims the checkout while it is current, and origin moves on afterwards
        subprocess.check_call([sys.executable, str(ua.code_sync()), "work-start", "--repo", str(self.work), "--branch", "main",
                               "--owner", "someone-else", "--available"], stdout=subprocess.DEVNULL)
        self.push({"app.py": "print('v2')\n"})
        record = self.record()
        self.assertEqual(record["action"], "skip")
        self.assertIn("owned by someone-else", record["reason"])
        self.assertEqual(git(self.work, "rev-parse", "HEAD"), self.work_head)

    def test_fetch_failure_is_reported_not_guessed(self):
        git(self.work, "remote", "set-url", "origin", str(self.tmp / "nowhere.git"))
        record = self.record()
        self.assertEqual(record["action"], "skip")
        self.assertIn("fetch failed", record["reason"])

    def test_app_that_just_restarted_is_left_alone_until_ignored(self):
        self.push({"app.py": "print('v2')\n"})
        with unittest.mock.patch.dict(os.environ, {"UPDATE_APPS_RECENT_MINUTES": "10"}):
            record = self.record(app=self.app(started=iso_now()))
            self.assertEqual(record["action"], "skip")
            self.assertIn("(re)started 0 min ago", record["reason"])
            self.assertEqual(git(self.work, "rev-parse", "HEAD"), self.work_head)
            self.assertEqual(self.record(app=self.app(started=iso_now()), ignore_hints=True)["action"], "pull")
            old = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 3600))
            self.assertEqual(self.record(app=self.app(started=old))["action"], "pull")

    def test_stale_app_that_just_restarted_waits_instead_of_restarting(self):
        time.sleep(1.2)
        started = iso_now()
        time.sleep(1.2)
        self.push({"app.py": "print('v2')\n"})
        self._pull()
        facts = ua.inspect(str(self.work))[0]
        with unittest.mock.patch.dict(os.environ, {"UPDATE_APPS_RECENT_MINUTES": "10"}):
            self.assertEqual(ua.decide_needs(ua.analyse(self.app(started=started), facts))[0], "wait")
            self.assertEqual(ua.decide_needs(ua.analyse(self.app(started=started), facts, ignore_recent=True))[0], "restart")
            self.scan_app = self.app(started=started)
            code, out = self.run_main("update")
        self.assertEqual(code, 0, out)
        self.assertNotIn("would run", out)
        self.assertIn("needs you: demo (wait)", out)

    def test_no_origin_is_not_called_a_fetch_failure(self):
        git(self.work, "remote", "remove", "origin")
        record = self.record()
        self.assertEqual(record["action"], "skip")
        self.assertEqual(record["reason"], "no origin remote: nothing to compare with")

    def test_doc_hints_pick_update_lines_and_skip_noise(self):
        (self.work / "AGENTS.md").write_text("@README.md\n")
        (self.work / "README.md").write_text(
            "# Demo\n"
            "After changing code: ./demo launchagent restart, then check.\n"
            '{"updated_at_utc": "2026-01-01"}\n'
            "Run `pip install -e .` after dependencies change.\n"
            "The updated_at_utc field is a timestamp.\n"
            "Nothing to see here.\n")
        hints = ua.doc_hints(str(self.work))
        self.assertEqual(len(hints), 2, hints)
        self.assertIn("README.md:2:", hints[0])
        self.assertIn("pip install", hints[1])

    def test_docs_hints_only_for_verdicts_that_need_a_person(self):
        (self.work / "README.md").write_text("Restart it with launchctl after an update.\n")
        for verdict, shown in (("restart", False), ("none", False), ("deploy", True), ("deps", True), ("manual-restart", True)):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                ua.print_needs("demo", verdict, "why", str(self.work))
            self.assertEqual("docs  README.md" in buf.getvalue(), shown, verdict)

    def test_other_process_in_the_checkout_blocks_until_ignored(self):
        self.push({"app.py": "print('v2')\n"})
        out = subprocess.run(["sh", "-c", '(cd "$1" && exec sleep 60) >/dev/null 2>&1 & echo $!', "sh", str(self.work)],
                             stdout=subprocess.PIPE, universal_newlines=True).stdout.strip()
        pid = int(out)
        self.addCleanup(lambda: os.kill(pid, 15) if _alive(pid) else None)
        time.sleep(0.3)
        record = self.record()
        self.assertEqual(record["action"], "skip")
        self.assertIn("in use by sleep (pid %d)" % pid, record["reason"])
        self.assertEqual(self.record(ignore_hints=True)["action"], "pull")

    def test_the_apps_own_process_is_not_busy(self):
        self.push({"app.py": "print('v2')\n"})
        out = subprocess.run(["sh", "-c", '(cd "$1" && exec sleep 60) >/dev/null 2>&1 & echo $!', "sh", str(self.work)],
                             stdout=subprocess.PIPE, universal_newlines=True).stdout.strip()
        pid = int(out)
        self.addCleanup(lambda: os.kill(pid, 15) if _alive(pid) else None)
        time.sleep(0.3)
        record = self.record(app=self.app(pid=pid))  # the app's server IS that process
        self.assertEqual(record["action"], "pull", record["reason"])

    # -- needs
    def _pull(self):
        record = self.record()
        self.assertEqual(record["action"], "pull", record["reason"])
        ok, message, _, _ = ua.pull_one(record, self.owner)
        self.assertTrue(ok, message)

    def verdict(self, **kw):
        app = self.app(**kw)
        facts = ua.inspect(str(self.work))[0]
        return ua.decide_needs(ua.analyse(app, facts))

    def test_needs_after_a_code_change_is_restart(self):
        time.sleep(1.2)
        started = iso_now()
        time.sleep(1.2)
        self.push({"app.py": "print('v2')\n", "README.md": "v2\n"})
        self._pull()
        verdict, reason = self.verdict(started=started)
        self.assertEqual(verdict, "restart", reason)
        self.assertIn("1 code/dependency file changed", reason)

    def test_needs_after_docs_only_is_none(self):
        time.sleep(1.2)
        started = iso_now()
        time.sleep(1.2)
        self.push({"README.md": "v2\n"})
        self._pull()
        self.assertEqual(self.verdict(started=started)[0], "none")

    def test_needs_with_dependency_files(self):
        time.sleep(1.2)
        started = iso_now()
        time.sleep(1.2)
        self.push({"requirements.txt": "flask\n"})
        self._pull()
        verdict, reason = self.verdict(started=started)
        self.assertEqual(verdict, "deps", reason)
        self.assertIn("requirements.txt", reason)

    def test_needs_current_when_started_after_the_pull(self):
        self.push({"app.py": "print('v2')\n"})
        self._pull()
        time.sleep(1.2)
        self.assertEqual(self.verdict(started=iso_now())[0], "current")

    def test_stale_process_is_found_even_though_nothing_is_behind(self):
        # an earlier pull (by anyone) left the process on old code: same question, same answer
        time.sleep(1.2)
        started = iso_now()
        time.sleep(1.2)
        self.push({"app.py": "print('v2')\n"})
        self._pull()
        record = self.record(app=self.app(started=started))
        self.assertEqual(record["action"], "current")
        self.assertEqual(ua.predicted(record)["verdict"], "restart")

    def test_copy_elsewhere_is_deploy_and_not_running_is_quiet(self):
        time.sleep(1.2)
        started = iso_now()
        time.sleep(1.2)
        self.push({"app.py": "print('v2')\n"})
        self._pull()
        verdict, reason = self.verdict(started=started, cwd=str(self.tmp / "release-1"))
        self.assertEqual(verdict, "deploy", reason)
        self.assertEqual(self.verdict(running=False)[0], "not-running")

    def test_dirty_checkout_holds_the_restart(self):
        time.sleep(1.2)
        started = iso_now()
        time.sleep(1.2)
        self.push({"app.py": "print('v2')\n"})
        self._pull()
        (self.work / "wip.py").write_text("x\n")
        self.assertEqual(self.verdict(started=started)[0], "hold")

    def test_prediction_before_the_pull(self):
        time.sleep(1.2)
        started = iso_now()
        time.sleep(1.2)
        self.push({"app.py": "print('v2')\n"})
        record = self.record(app=self.app(started=started))
        self.assertEqual(record["action"], "pull")
        self.assertEqual(ua.predicted(record)["verdict"], "restart")
        self.assertEqual(git(self.work, "rev-parse", "HEAD"), self.work_head, "predicting must not pull")

    # -- the whole command
    def run_main(self, *argv, hook=True):
        scan = self.tmp / "scan.json"
        scan.write_text(json.dumps({"apps": [self.scan_app]}))
        env = {"UPDATE_APPS_SCAN": str(scan)}
        if hook:
            env["UPDATE_APPS_NO_RESTART_EXEC"] = "1"
        buf = io.StringIO()
        with unittest.mock.patch.dict(os.environ, env), contextlib.redirect_stdout(buf):
            code = ua.main(list(argv))
        return code, buf.getvalue()

    def test_update_command_end_to_end(self):
        time.sleep(1.2)
        started = iso_now()
        time.sleep(1.2)
        self.push({"app.py": "print('v2')\n"}, "second")
        self.scan_app = self.app(started=started)
        code, out = self.run_main("update", "--dry-run")
        self.assertEqual(code, 0, out)
        self.assertIn("demo", out)
        self.assertIn("after the pull: 1 code/dependency file changed", out)
        self.assertEqual(git(self.work, "rev-parse", "HEAD"), self.work_head, "--dry-run must not pull")
        code, out = self.run_main("update")
        self.assertEqual(code, 0, out)
        self.assertEqual(git(self.work, "rev-parse", "HEAD"), git(self.work, "rev-parse", "origin/main"))
        self.assertIn("second", out)
        self.assertIn("would run: launchctl kickstart -k gui/%d/com.test.app" % os.getuid(), out)
        self.assertIn("done:", out)
        code, out = self.run_main("update", "--no-restart")
        self.assertIn("needs you: demo (restart)", out)
        self.assertNotIn("would run", out)

    def test_update_fetch_failure_closes_log_with_nonzero_exit(self):
        self.scan_app = self.app()
        failure = "could not read Username for 'https://github.com': terminal prompts disabled"
        with unittest.mock.patch.object(ua, "fetch", return_value=failure), \
                unittest.mock.patch.object(ua, "pull_one") as pull, \
                unittest.mock.patch.object(ua, "restart_app") as restart:
            for flags in ((), ("--dry-run",)):
                with self.subTest(flags=flags):
                    code, out = self.run_main("update", *flags)
                    self.assertEqual(code, 1, out)
                    self.assertIn("FAILED:    demo: fetch failed: " + failure, out)
                    self.assertRegex(out, r"== finished .* exit 1")
            pull.assert_not_called()
            restart.assert_not_called()
        self.assertEqual(git(self.work, "rev-parse", "HEAD"), self.work_head)

    def test_update_without_origin_remains_an_expected_skip(self):
        git(self.work, "remote", "remove", "origin")
        self.scan_app = self.app()
        code, out = self.run_main("update")
        self.assertEqual(code, 0, out)
        self.assertIn("no origin remote: nothing to compare with", out)
        self.assertNotIn("FAILED:", out)
        self.assertRegex(out, r"== finished .* exit 0")

    def test_status_json_and_unknown_id(self):
        self.scan_app = self.app()
        code, out = self.run_main("status", "--json")
        rows = json.loads(out)
        self.assertEqual(rows[0]["id"], "demo")
        self.assertEqual(rows[0]["action"], "current")
        self.assertEqual(ua.main.__name__, "main")
        scan = self.tmp / "scan.json"
        with unittest.mock.patch.dict(os.environ, {"UPDATE_APPS_SCAN": str(scan)}):
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                self.assertEqual(ua.main(["status", "nope"]), 2)
            self.assertIn("not a registered app", err.getvalue())

    def test_unregistered_apps_are_not_touched(self):
        self.scan_app = dict(self.app(), registered=False)
        code, out = self.run_main("status")
        self.assertIn("0 apps", out)
        code, out = self.run_main("update", "demo")  # not even when named
        self.assertEqual(code, 2)
        self.assertIn("FAILED:    not a registered app", out)
        self.assertIn("== finished", out)  # the log block still closes after a failure
        self.assertEqual(git(self.work, "rev-parse", "HEAD"), self.work_head)

    def test_update_prints_a_header_and_a_footer(self):
        self.scan_app = self.app()
        code, out = self.run_main("update", "--dry-run")
        self.assertTrue(out.startswith("== update-apps "), out)
        self.assertIn("(manual)", out.splitlines()[0])
        self.assertTrue(out.rstrip().endswith("exit 0"), out)
        with unittest.mock.patch.dict(os.environ, {"UPDATE_APPS_SCHEDULED": "1"}):
            code, out = self.run_main("update", "--dry-run")
        self.assertIn("(scheduled)", out.splitlines()[0])

    def test_busy_code_sync_lock_is_waited_out_for_pull_and_release(self):
        self.push({"app.py": "print('v2')\n"})
        record = self.record()
        stub = self.tmp / "code_sync_stub.py"
        stub.write_text(
            "import os, sys, json\n"
            "args = sys.argv[1:]\n"
            "marker = os.path.join(%r, 'seen-' + args[0])\n"
            "if args[0] in ('work-start', 'release') and not os.path.exists(marker):\n"
            "    open(marker, 'w').close()\n"
            "    print(json.dumps({'state': 'refused', 'error': 'Another sync operation is running (or interrupted); inspect'}))\n"
            "    sys.exit(2)\n"
            "os.execv(sys.executable, [sys.executable, %r] + args)\n" % (str(self.tmp), str(ua.code_sync())))
        with unittest.mock.patch.dict(os.environ, {"CODE_SYNC": str(stub)}), unittest.mock.patch("updateapps.time.sleep") as nap:
            ok, message, old, new = ua.pull_one(record, self.owner)
        self.assertTrue(ok, message)
        self.assertEqual(nap.call_count, 2, "one wait for work-start, one for release")
        self.assertEqual(git(self.work, "rev-parse", "HEAD"), new)
        self.assertIsNone(ua.inspect(str(self.work))[0]["owner"], "the lease must not be left behind")

    def test_lock_that_never_frees_is_reported_with_the_release_command(self):
        self.push({"app.py": "print('v2')\n"})
        record = self.record()
        stub = self.tmp / "always_busy.py"
        stub.write_text(
            "import os, sys, json\n"
            "args = sys.argv[1:]\n"
            "if args[0] == 'release':\n"
            "    print(json.dumps({'state': 'refused', 'error': 'Another sync operation is running (or interrupted); inspect'}))\n"
            "    sys.exit(2)\n"
            "os.execv(sys.executable, [sys.executable, %r] + args)\n" % str(ua.code_sync()))
        with unittest.mock.patch.dict(os.environ, {"CODE_SYNC": str(stub)}), unittest.mock.patch("updateapps.time.sleep"):
            ok, message, old, new = ua.pull_one(record, self.owner)
        self.assertFalse(ok)
        self.assertIn("could not release the code_sync lease", message)
        self.assertIn("release --repo %s --owner %s" % (self.work, self.owner), message)


class OtherCheckouts(unittest.TestCase):
    """The app (work) also runs code from lib, a separate checkout that is committed to by hand.  Repos's
    scratch repositories and helpers, without running its tests a second time."""
    push, app, record, _pull, run_main = Repos.push, Repos.app, Repos.record, Repos._pull, Repos.run_main

    def setUp(self):
        Repos.setUp(self)
        self.lib = self.tmp / "lib"
        subprocess.check_call(["git", "init", "-q", "-b", "main", str(self.lib)])
        (self.lib / "pkg").mkdir()
        (self.lib / "demo").mkdir()
        self.commit_lib({"pkg/core.py": "v1\n", "demo/web.py": "v1\n", "pkg/old.py": "v1\n"})
        self.push({ua.WATCH_FILE: json.dumps({"also_runs": [{"repo": "../lib", "paths": ["pkg/*.py"]}]})})
        self._pull()

    def commit_lib(self, files, message="lib change"):
        for name, text in files.items():
            (self.lib / name).write_text(text)
        git(self.lib, "add", "-A")
        git(self.lib, "commit", "-q", "-m", message)

    def started_now(self):
        time.sleep(1.2)
        started = iso_now()
        time.sleep(1.2)
        return started

    def needs_info(self, started):
        return ua.analyse(self.app(started=started), ua.inspect(str(self.work))[0])

    def test_a_commit_to_watched_code_is_a_restart_that_names_the_checkout(self):
        started = self.started_now()
        self.commit_lib({"pkg/core.py": "v2\n"})
        info = self.needs_info(started)
        self.assertEqual(info["watched"], ["lib/pkg/core.py"])
        self.assertEqual(info["notes"], [])
        verdict, reason = ua.decide_needs(info)
        self.assertEqual(verdict, "restart", reason)
        self.assertIn("1 file of lib, which it also runs, changed since it started (lib/pkg/core.py)", reason)

    def test_unwatched_paths_and_older_commits_do_not_count(self):
        self.commit_lib({"pkg/core.py": "v2\n"})  # before the process started: it runs this already
        started = self.started_now()
        self.commit_lib({"demo/web.py": "v2\n"})  # not declared
        info = self.needs_info(started)
        self.assertEqual(info["watched"], [])
        self.assertEqual(ua.decide_needs(info)[0], "current")

    def test_uncommitted_edits_since_the_start_hold_older_ones_do_not(self):
        (self.lib / "pkg" / "old.py").write_text("wip before the start\n")  # the process loaded this
        (self.lib / "pkg" / "scratch.py").write_text("untracked before the start\n")
        started = self.started_now()
        info = self.needs_info(started)
        self.assertEqual((info["watched"], info["watched_dirty"]), ([], 0))
        self.assertEqual(ua.decide_needs(info)[0], "current")
        (self.lib / "demo" / "web.py").write_text("wip, not declared\n")
        self.assertEqual(ua.decide_needs(self.needs_info(started))[0], "current")
        (self.lib / "pkg" / "core.py").write_text("wip after the start\n")
        info = self.needs_info(started)
        self.assertEqual((info["watched"], info["watched_dirty"]), (["lib/pkg/core.py"], 1))
        verdict, reason = ua.decide_needs(info)
        self.assertEqual(verdict, "hold", reason)

    def test_a_watched_checkout_that_is_gone_is_a_note_not_a_failure(self):
        started = self.started_now()
        shutil.rmtree(str(self.lib))
        info = self.needs_info(started)
        self.assertEqual(info["watched"], [])
        self.assertEqual(len(info["notes"]), 1)
        self.assertIn("is not a git checkout on this Mac", info["notes"][0])
        self.assertEqual(ua.decide_needs(info)[0], "current")

    def test_update_restarts_for_the_other_checkout_and_needs_reports_it(self):
        started = self.started_now()
        self.commit_lib({"pkg/core.py": "v2\n"})
        self.scan_app = self.app(started=started)
        code, out = self.run_main("needs", "demo")
        self.assertEqual(code, 0, out)
        self.assertIn("demo: restart: 1 file of lib", out)
        self.assertIn("changed  lib/pkg/core.py", out)
        code, out = self.run_main("status", "--no-fetch")
        self.assertIn("-> restart 1 file of lib", out)
        code, out = self.run_main("update")
        self.assertEqual(code, 0, out)
        self.assertIn("nothing to pull", out)
        self.assertIn("demo: restart: 1 file of lib, which it also runs", out)
        self.assertIn("would run: launchctl kickstart -k gui/%d/com.test.app" % os.getuid(), out)

    def test_a_bad_declaration_is_shown_and_the_run_goes_on(self):
        self.push({ua.WATCH_FILE: "{oops"})
        self._pull()
        self.scan_app = self.app(started=self.started_now())
        code, out = self.run_main("update")
        self.assertEqual(code, 0, out)
        self.assertIn("demo: note: %s is not" % ua.WATCH_FILE, out)
        self.assertIn("done:", out)


def _alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


import unittest.mock  # noqa: E402  (used by Repos.run_main)

if __name__ == "__main__":
    unittest.main()
