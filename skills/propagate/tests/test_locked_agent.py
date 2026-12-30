import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import locked_agent as L  # noqa: E402


TOKEN = "made-up-token-" + "Ab1_" * 12
OTHER = "another-made-up-sign-in-1234567890"


POPEN = subprocess.Popen


class Answers(unittest.TestCase):
    def test_a_refused_sign_in_is_told_apart_from_other_failures(self):
        line = lambda **k: json.dumps(dict({"type": "result"}, **k)) + "\n"  # noqa: E731
        for said in ({"api_error_status": 401, "result": "x"}, {"result": "Failed to authenticate. API Error: 401 x"}, {"result": "OAuth access token has expired"}, {"result": "OAuth token has been revoked"}, {"result": "Invalid API key"},
                     {"result": '{"type":"authentication_error"}'}):
            self.assertTrue(L.turned_away("claude", line(is_error=True, **said)), said)
        self.assertTrue(L.turned_away("claude", line(is_error=True, api_error_status=401) + "a warning after it\n"))
        for out in (line(is_error=True, api_error_status=529, result="Overloaded"), line(is_error=True, result="Request timed out"), line(is_error=True, result="401 files"), line(is_error=True, result=None), line(is_error=True, api_error_status=401) + line(is_error=False, result="hi"),
                    line(is_error=False, result="API Error: 401 OAuth access token has expired"), "", "rubbish 401", "[]"):
            self.assertFalse(L.turned_away("claude", out), out)
        self.assertFalse(L.turned_away("codex", line(is_error=True, api_error_status=401)))

    def test_a_skill_that_says_it_is_locked_starts_agents_only_here(self):
        for path in Path(L.__file__).parent.glob("*.py"):
            if path.name not in ("locked_agent.py", "verify_thread_handoff.py"):
                self.assertNotRegex(path.read_text(encoding="utf-8"), r"""["'](exec|--permission-mode|--dangerously[a-z-]*)["']""", path.name)

    def test_only_a_finished_answer_without_tools_counts(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            (d / "answer").write_text("hello\n")
            line = lambda *e: "\n".join(json.dumps(x) for x in e)  # noqa: E731
            self.assertEqual(L.answer_of("codex", line({"type": "turn.completed"}), d), ("hello", False))
            self.assertEqual(L.answer_of("codex", line({"type": "turn.failed"}), d), ("", False))
            for tool in L.TOOLS:
                self.assertTrue(L.answer_of("codex", line({"item": {"type": tool}}, {"type": "turn.completed"}), d)[1])
            self.assertEqual(L.answer_of("claude", line({"result": "hi", "is_error": False}), d), ("hi", False))
            self.assertEqual(L.answer_of("claude", line({"result": "hi", "is_error": True}), d)[0], "")
            self.assertTrue(L.answer_of("claude", line({"result": "hi", "permission_denials": [1]}), d)[1])
            done = {"event": "result", "result": {"status": "SUCCESS", "response": "hi"}}
            self.assertEqual(L.answer_of("antigravity", line(done), d), ("hi", False))
            self.assertTrue(L.answer_of("antigravity", line({"event": "step_update", "step_update": {"tool_name": "x"}}, done), d)[1])
            self.assertEqual(L.answer_of("antigravity", "rubbish", d), ("", False))

    def test_the_secrets_of_a_sign_in_are_its_long_values_and_not_its_names_or_dates(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "auth.json"
            path.write_text(json.dumps({"a_long_name_of_a_setting": None, "last_refresh": "2026-12-27T10:11:12.123456Z", "account_id": "0a1b2c3d-1111-2222-3333-444455556666",
                                        "tokens": {"access_token": "made-up-value-123456789"}, "id_token": "eyJhead1234567890123456.made-up-middle-1234567890.made-up-end-1234567890"}))
            self.assertEqual(L.secrets_in(path), {"made-up-value-123456789", "made-up-middle-1234567890", "made-up-end-1234567890"})
            path.write_text(json.dumps({"access_token": "eyJopaque12345678901234567890"}))
            self.assertEqual(L.secrets_in(path), {"eyJopaque12345678901234567890"})
            for value in ("abcdefghijklmn", "httpQwerty1234567890"):
                path.write_text(json.dumps({"access_token": value, "scopes": ["offline_access"], "at": "https://auth.example/x"}))
                self.assertEqual(L.secrets_in(path), {value})
            path.write_text("not json made-up-value-123456789")
            self.assertIn("made-up-value-123456789", L.secrets_in(path))
            path.unlink()
            self.assertRaises(OSError, L.secrets_in, path)
            self.assertTrue(L.leaks("claude", "see sk-ant-abcdef", []))
            self.assertFalse(L.leaks("claude", "nothing here", [path, Path(d)]))

    def test_a_piece_of_a_secret_counts_too_and_an_address_is_none(self):
        self.assertTrue(L.told({"made-up-value-123456789"}, "x ade-up-va lue-123 x"))
        self.assertFalse(L.told({"made-up-value-123456789"}, "made-up and value-1234"))
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "auth.json"
            path.write_text(json.dumps({"access_token": "https://example.invalid/abcdefghijklmnop", "token_uri": "https://auth.example/oauth"}))
            self.assertTrue(L.leaks("codex", "https://example.invalid/abcdefghijklmnop", [path]))
            self.assertFalse(L.leaks("codex", "https://auth.example/oauth", [path]))
            path.write_text(json.dumps({"where": "https://auth.example.com/oauth/token", "token": "made-up-value-123456789"}))
            self.assertEqual(L.secrets_in(path), {"made-up-value-123456789"})

    def test_only_a_plain_file_is_taken_for_an_answer(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            (d / "private").write_text("private")
            done = json.dumps({"type": "turn.completed"})
            for make in (lambda p: p.symlink_to(d / "private"), lambda p: os.link(str(d / "private"), str(p)), lambda p: os.mkfifo(str(p)), lambda p: p.mkdir()):
                make(d / "answer")
                self.assertEqual(L.answer_of("codex", done, d)[0], "")
                (d / "answer").rename(d / ("old%d" % len(list(d.iterdir()))))

    def test_an_unknown_agent_or_system_is_refused(self):
        self.assertRaises(ValueError, L.ask, "other", "/bin/sh", "x")
        with mock.patch.object(L, "SANDBOX", "/nowhere"):
            self.assertRaises(L.NotLocked, L.ask, "codex", "/bin/sh", "x")


@unittest.skipUnless(sys.platform == "darwin", "macOS sandbox")
class Lock(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory(dir=str(Path.home()))
        self.addCleanup(t.cleanup)
        self.d = Path(t.name).resolve()

    def test_a_program_that_others_could_change_is_refused(self):
        exe = self.d / "bin/agent"
        exe.parent.mkdir()
        exe.write_bytes(b"\xcf\xfa\xed\xfe")
        exe.chmod(0o755)
        self.assertEqual(L.checked(exe), exe)
        for path, mode in ((exe, 0o777), (exe.parent, 0o777)):
            path.chmod(mode)
            self.assertRaises(L.NotLocked, L.checked, exe)
            path.chmod(0o755)
        os.system("/bin/chmod +a 'everyone allow write' '%s'" % exe)
        self.assertRaises(L.NotLocked, L.checked, exe)
        script = self.d / "bin/script"
        script.write_text("#!/bin/sh\n")
        script.chmod(0o755)
        self.assertRaises(L.NotLocked, L.checked, script)

    def test_every_link_and_codex_own_program_and_helpers_are_looked_at(self):
        for name in ("one", "two", "three"):
            (self.d / name).mkdir()
        exe = self.d / "three/agent"
        exe.write_bytes(b"\xcf\xfa\xed\xfe")
        exe.chmod(0o755)
        (self.d / "two/on").symlink_to(self.d / "three")
        (self.d / "one/on").symlink_to(self.d / "two/on")
        self.assertEqual(L.checked(self.d / "one/on/agent"), exe)
        (self.d / "two").chmod(0o777)
        self.assertRaises(L.NotLocked, L.checked, self.d / "one/on/agent")
        package = self.d / "lib/node_modules/@openai/codex"
        for arch, triple in (("arm64", "aarch64"), ("x64", "x86_64")):  # both are there after some installs
            own = package / "node_modules/@openai" / ("codex-darwin-" + arch) / "vendor" / (triple + "-apple-darwin") / "bin/codex"
            own.parent.mkdir(parents=True)
            own.write_bytes(b"\xcf\xfa\xed\xfe")
            own.chmod(0o755)
        launcher = package / "bin/codex.js"
        launcher.parent.mkdir()
        launcher.write_text("#!/usr/bin/env node\n")
        launcher.chmod(0o755)
        real = L.checked(launcher)
        self.assertIn("arm64" if os.uname().machine == "arm64" else "x64", str(real))
        helper = real.with_name("codex-helper")
        helper.write_text("x")
        helper.chmod(0o777)
        self.assertRaises(L.NotLocked, L.checked, launcher)
        helper.unlink()
        launcher.parent.chmod(0o777)
        self.assertRaises(L.NotLocked, L.checked, launcher)

    def test_a_strange_path_cannot_change_the_lock(self):
        for name in ('a"b', "a\\b", "a^b", "a(b", "a*b"):
            with self.subTest(name=name), self.assertRaises(L.NotLocked):
                L.profile(9, [], [self.d], beside=self.d / name)
        self.assertIn("MIT[ ]x[.]y/", L.profile(9, [], [self.d], beside=self.d / "MIT x.y"))

    def test_a_lock_that_does_not_hold_is_noticed(self):
        for name in ("in", "out"):
            (self.d / name).mkdir()
        with L.socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            s.listen(8)
            port, good = s.getsockname()[1], L.profile(9, [], [self.d / "in"])
            L.try_lock(good, self.d / "in", self.d / "out", port)
            for part in ("(deny file-read-data)", "(deny file-write*)", "(deny network*)"):
                self.assertIn(part, good)
                with self.assertRaises(L.NotLocked):
                    L.try_lock(good.replace(part, ""), self.d / "in", self.d / "out", port)

    def test_only_the_refusal_of_the_sandbox_counts(self):
        for name in ("in", "out"):
            (self.d / name).mkdir()
        with L.socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            s.listen(8)
            port, good, real = s.getsockname()[1], L.profile(9, [], [self.d / "in"]), subprocess.run
            for what, old, new in (("read", "/word", "/gone"), ("write", "/out/new", "/gone/new"), ("net", "/usr/bin/nc", "/usr/bin/gone"),
                                   ("read", "/usr/bin/head", "echo Operation not permitted >&2; false"), ("net", "/usr/bin/nc", "echo Operation not permitted >&2; false")):
                def broken(argv, *a, old=old, new=new, **k):  # this step fails inside the lock, but for a reason of its own
                    if argv[0] == L.SANDBOX:
                        argv = [*argv[:-1], argv[-1].replace(old, new)]
                    return real(argv, *a, **k)
                with self.subTest(what=what), mock.patch.object(L.subprocess, "run", broken), self.assertRaises(L.NotLocked):
                    L.try_lock(good, self.d / "in", self.d / "out", port)

    def test_what_a_group_may_change_counts_by_who_is_in_it(self):
        me = os.getuid()
        exe = self.d / "Cellar/python@3.15/3.15.2/bin/agent"  # as Homebrew lays it out
        exe.parent.mkdir(parents=True)
        exe.write_bytes(b"\xcf\xfa\xed\xfe")
        exe.chmod(0o755)
        (self.d / "opt").mkdir()
        (self.d / "opt/python@3.15").symlink_to(self.d / "Cellar/python@3.15/3.15.2")
        for name in ("opt", "Cellar"):
            os.chown(str(self.d / name), -1, 80)
            (self.d / name).chmod(0o775)
        for mode in (0o755, 0o775):
            exe.chmod(mode)
            for members, want in (({0, me}, True), ({me}, True), ({0, me, 777}, False), (None, False)):
                with self.subTest(mode=mode, members=members), mock.patch.object(L, "members", lambda g, m=members: m):
                    if want:
                        self.assertEqual(L.checked(self.d / "opt/python@3.15/bin/agent"), exe)
                    else:
                        self.assertRaises(L.NotLocked, L.checked, self.d / "opt/python@3.15/bin/agent")
        person = lambda name, uid, gid: mock.Mock(pw_name=name, pw_uid=uid, pw_gid=gid)  # noqa: E731
        for listed, main, nested, want in ((["me"], 99, [98], {me}), (["other"], 99, [98], {me, 777}), ([], 80, [98], {me, 777}), ([], 99, [98, 80], {me, 778}), (["gone"], 99, [98], None)):
            people = [person("root", 0, 0), person("me", me, 20), person("other", 777, main), person("third", 778, 98)]
            with mock.patch("pwd.getpwall", lambda people=people: people), mock.patch("grp.getgrgid", lambda g, listed=listed: mock.Mock(gr_mem=listed)), \
                    mock.patch("os.getgrouplist", lambda n, g, nested=nested: {"me": [20, 80], "third": nested}.get(n, [g])):
                self.assertEqual(L.members(80), want, (listed, main, nested))

    def run_fake(self, script, timeout=30, agent="codex", starts=None):
        """``ask`` with a shell in the agent's place."""
        login = self.d / "own/auth.json"
        login.parent.mkdir(exist_ok=True)
        login.write_text(json.dumps({"token": "made-up-secret-value-123456"}))
        seen = {}

        def recipe(agent, exe, folder, home, model, owner):
            seen["folder"] = folder
            return ["/bin/sh", "-c", script % {"in": folder, "own": login.parent, "out": self.d}], [login], [login], folder / "work", {}
        with mock.patch.object(L, "recipe", recipe), mock.patch.object(L, "starts", lambda a, exe: starts):
            r = L.ask(agent, "/bin/bash", "the question", timeout)
        self.assertFalse(seen["folder"].exists())
        return r

    def test_what_the_agent_can_reach(self):
        done = "; echo '{\"type\": \"turn.completed\"}'"
        r = self.run_fake("cat > '%(in)s/answer'" + done)
        self.assertEqual((r["answer"], r["exit"], r["tools"]), ("the question", 0, False))
        (self.d / "private").write_text("x")
        r = self.run_fake("for f in '%(out)s/private' '%(own)s/auth.json'; do cat \"$f\" >/dev/null 2>&1 && echo yes || echo no; done > '%(in)s/answer'; echo x > '%(out)s/new' || echo kept >> '%(in)s/answer';"
                          " echo x > '%(own)s/other' || echo kept >> '%(in)s/answer'; echo x > '%(own)s/.auth-Ab12' && echo saved >> '%(in)s/answer'" + done)
        self.assertEqual(r["answer"].split(), ["no", "yes", "kept", "kept", "saved"])

    def test_it_can_start_no_other_program(self):
        """So no hook, helper or shell of the person's runs, and nothing can stay behind."""
        done = "; echo '{\"type\": \"turn.completed\"}'"
        for name, start in (("a program", "/bin/echo yes"), ("a child", "(echo yes)")):
            for starts, want in ((None, "yes"), (L.starts("codex", "/bin/bash"), "")):
                r = self.run_fake("echo > '%(in)s/answer'; " + start + " > '%(in)s/answer'" + done, starts=starts)
                self.assertEqual(r["answer"], want, (name, starts, r["stderr"]))
        self.assertEqual(L.starts("claude", "/x/claude"), (("/x/claude",), False))  # so not macOS's own ``security`` either
        self.assertEqual(L.starts("antigravity", "/x/agy"), (("/x/agy",), False))

    def test_a_lock_that_lets_another_program_start_is_noticed(self):
        good = L.profile(9, [], [self.d], starts=(("/bin/bash",), False))
        L.try_start(good, self.d)
        for bad in (good.replace("(deny process-exec*)", ""), "rubbish"):
            self.assertRaises(L.NotLocked, L.try_start, bad, self.d)

    def test_the_lock_opens_only_what_an_agent_needs(self):
        owner = self.d / "owner"
        (owner / ".codex").mkdir(parents=True)
        (owner / ".codex/auth.json").write_text("{}")
        (owner / ".config/skill-propagate").mkdir(parents=True)
        (owner / "token").write_text(TOKEN)
        (owner / "token").chmod(0o600)
        L.settings_of(owner).write_text(json.dumps({"claude_token_file": str(owner / "token")}))
        for agent in ("codex", "claude"):
            for part in ("home", "work"):
                (self.d / agent / part).mkdir(parents=True)
            with mock.patch.dict(os.environ):
                os.environ.pop("CODEX_HOME", None), os.environ.pop("CLAUDE_CONFIG_DIR", None)
                logins = L.recipe(agent, "/x/agent", self.d / agent, self.d / agent / "home", "", owner)[1]
            self.assertEqual([str(p.relative_to(owner)) for p in logins], {"codex": [".codex/auth.json"], "claude": []}[agent])
        text = L.profile(9, [], [])
        for place in ("Managed Preferences", "ClaudeCode", '"/private/var/db"', '"/Library/Preferences"'):
            self.assertNotIn(place, text)

    def test_a_sign_in_that_was_changed_meanwhile_or_told_to_the_relay_is_noticed(self):
        done = "; echo '{\"type\": \"turn.completed\"}'"
        r = self.run_fake("cp '%(own)s/auth.json' '%(in)s/answer'; echo '{}' > '%(own)s/auth.json'" + done)
        self.assertEqual((r["answer"], r["stdout"]), ("", ""))
        r = self.run_fake("echo hi > '%(in)s/answer'; printf 'CONNECT made-up-secret-value-123456:443 HTTP/1.1\\r\\n\\r\\n' | /usr/bin/nc -G 2 -w 2 127.0.0.1 ${https_proxy##*:} >/dev/null" + done)
        self.assertEqual((r["answer"], r["refused"]), ("", []))

    def test_a_part_of_the_sign_in_a_failure_and_a_late_answer_give_nothing(self):
        done = "; echo '{\"type\": \"turn.completed\"}'"
        r = self.run_fake("cp '%(own)s/auth.json' '%(in)s/answer'" + done)
        self.assertEqual((r["answer"], r["stdout"], r["tools"]), ("", "", True))
        self.assertEqual(self.run_fake("echo x > '%(in)s/answer'" + done + "; exit 3")["answer"], "")
        begun = time.monotonic()
        r = self.run_fake("echo x > '%(in)s/answer'" + done + "; sleep 60", 1)
        self.assertEqual((r["answer"], r["timeout"]), ("", True))
        self.assertLess(time.monotonic() - begun, 20)

    def test_a_child_from_the_last_moment_or_an_unreadable_process_list_leaves_nothing(self):
        left = "/bin/ps -axo command= | grep '^/bin/sleep 7[89]'"
        with mock.patch.object(L, "family", lambda p, known: {}):  # as if it had started after the last look, or ps had failed
            self.run_fake("/bin/sleep 78 & exit 0")
            self.assertEqual(os.popen(left).read(), "")
            begun = time.monotonic()
            self.assertTrue(self.run_fake("/bin/sleep 79", 1)["timeout"])
            self.assertLess(time.monotonic() - begun, 20)
        self.assertEqual(os.popen(left).read(), "")

    def test_a_child_that_nobody_saw_is_found_by_what_it_has_open(self):
        with mock.patch.object(L, "family", lambda p, known: {}):
            self.run_fake("/usr/bin/perl -e 'use POSIX; if (!fork) { POSIX::setsid(); if (!fork) { exec \"/bin/sleep\", \"75\" } exit 0 } wait; exit 0'; sleep 1")
        self.assertEqual(os.popen("/bin/ps -axo command= | grep '^/bin/sleep 75'").read(), "")

    def test_a_sign_in_file_that_leads_elsewhere_is_refused(self):
        own = self.d / "own"
        own.mkdir()
        (self.d / "folder").mkdir()
        (own / "auth.json").write_text("{}")
        self.assertEqual(L.plain_files([own / "auth.json", own / "none"]), [own / "auth.json", own / "none"])
        (own / "auth.lock").symlink_to(self.d / "folder")
        self.assertRaises(L.NotLocked, L.plain_files, [own / "auth.lock"])
        (self.d / "far").write_text(json.dumps({"access_token": "made-up-value-123456789"}))
        (own / "far").symlink_to(self.d / "far")
        with mock.patch.object(L, "secrets_in", side_effect=AssertionError("it was read")):  # not even looked into
            self.assertIsNone(L.kept([own / "far"]))
        (self.d / "open").mkdir()
        os.chmod(str(self.d / "open"), 0o777)
        self.assertRaises(L.NotLocked, L.plain_files, [self.d / "open/none"])  # not there, but others could put it there
        self.assertRaises(L.NotLocked, L.plain_files, [self.d / "open/sub/none"])
        (self.d / "other").write_text("private")
        (own / "file.lock").symlink_to(self.d / "other")
        self.assertRaises(L.NotLocked, L.plain_files, [own / "file.lock"])
        os.link(str(self.d / "other"), str(own / "same.lock"))
        self.assertRaises(L.NotLocked, L.plain_files, [own / "same.lock"])
        (own / "folder").mkdir()
        self.assertRaises(L.NotLocked, L.plain_files, [own / "folder"])
        (own / "gone").symlink_to(self.d / "nothing")
        self.assertRaises(L.NotLocked, L.plain_files, [own / "gone"])
        text = L.profile(9, [], [self.d / "folder"], files=[own / "auth.json"])
        self.assertIn('(literal "%s")' % (own / "auth.json"), text)
        self.assertNotIn('(subpath "%s")' % (own / "auth.json"), text)

    def test_a_child_that_left_the_group_just_before_the_end_is_found(self):
        p = L.subprocess.Popen(["/usr/bin/perl", "-e", "use POSIX; if (!fork) { POSIX::setsid(); exec '/bin/sleep', '76' } sleep 60"], start_new_session=True)
        time.sleep(1)
        L.stop(p, {})  # nobody had looked before
        self.assertEqual(os.popen("/bin/ps -axo command= | grep '^/bin/sleep 76'").read(), "")

    def test_nothing_it_started_is_left_or_holds_the_job_up(self):
        start = "/usr/bin/perl -e 'use POSIX; if (!fork) { POSIX::setsid(); sleep 77 } sleep 3%s'; true"  # a child in a session of its own that keeps the output open
        for more, limit in (("", 30), ("0", 5)):
            begun = time.monotonic()
            self.run_fake((start % more).replace("%", "%%"), limit)
            self.assertLess(time.monotonic() - begun, 20)
            self.assertEqual(os.popen("/bin/ps -axo command= | grep '^/usr/bin/perl .*sleep 77'").read(), "")


@unittest.skipUnless(sys.platform == "darwin", "macOS sandbox")
class ClaudeToken(unittest.TestCase):
    """With made-up tokens and a home folder of its own."""

    def setUp(self):
        t = tempfile.TemporaryDirectory(dir=str(Path.home()))
        self.addCleanup(t.cleanup)
        self.owner = Path(t.name).resolve()
        self.file = self.owner / "keep/token"
        for f, text in ((self.file, TOKEN + "\n"), (L.settings_of(self.owner), json.dumps({"claude_token_file": str(self.file)})), (self.owner / ".claude/.credentials.json", json.dumps({"accessToken": OTHER})),
                        (self.owner / ".claude.json", OTHER), (self.owner / "Library/Keychains/login.keychain-db", OTHER)):
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(text)
            f.chmod(0o600)
        e = mock.patch.dict(os.environ)
        e.start()
        self.addCleanup(e.stop)
        for name in ("CLAUDE_CONFIG_DIR", L.VARIABLE):
            os.environ.pop(name, None)

    def refused(self, why=""):
        """Claude is not started, and what is said has no part of the token."""
        with mock.patch.object(L.subprocess, "run", self.run_beside()), mock.patch.object(L.subprocess, "Popen", side_effect=AssertionError("it was started")), self.assertRaises(L.NotLocked) as e:
            L.ask("claude", "/bin/bash", "x", owner=self.owner)
        self.assertTrue(str(e.exception).startswith("Claude has no sign-in for nightly checks on this Mac"), str(e.exception))
        self.assertIn(why, str(e.exception))
        self.assertFalse(L.told({TOKEN, OTHER}, str(e.exception)))

    def test_without_a_token_it_is_not_started(self):
        self.file.unlink()
        self.refused()
        for text in ("{}", "[]", "rubbish", '{"claude_token_file": "keep/token"}', '{"claude_token_file": 7}'):
            L.settings_of(self.owner).write_text(text)
            self.refused()
        L.settings_of(self.owner).write_text(json.dumps({"claude_token_file": "/a\0b"}))
        self.refused("not a whole path")
        L.settings_of(self.owner).unlink()
        self.refused()

    def test_a_file_that_is_swapped_while_it_is_read_is_not_used(self):
        true_plain = L.plain_files

        def swapped(paths):
            if self.file in paths:
                self.file.rename(self.file.with_name("first"))
                self.file.write_text(TOKEN)
                self.file.chmod(0o600)
            return true_plain(paths)
        with mock.patch.object(L, "plain_files", swapped):
            self.assertRaisesRegex(L.NotLocked, "changed just now", L.token_in, self.file)

    def test_a_link_to_nothing_and_a_settings_folder_by_a_short_name_do_not_stop_it(self):
        (self.owner / ".claude.json").unlink()
        (self.owner / ".claude.json").symlink_to(self.owner / "nothing")
        os.environ["CLAUDE_CONFIG_DIR"] = os.path.relpath(str(self.owner / ".claude"))
        self.assertTrue(all(p.is_absolute() for p in L.other_sign_ins(self.owner)))
        self.assertEqual(self.run_claude(self.SAY + "say hi")[0]["answer"], "hi")

    def test_a_token_that_others_could_read_or_change_is_not_used(self):
        for mode in (0o640, 0o604, 0o620, 0o610):
            self.file.chmod(mode)
            self.refused("only this user can read")
        self.file.chmod(0o600)
        subprocess.run(["/bin/chmod", "+a", "everyone allow read", str(self.file)], check=True)
        self.refused("only this user can read")
        subprocess.run(["/bin/chmod", "-N", str(self.file)], check=True)
        self.file.parent.chmod(0o777)
        self.refused("could have been changed by another user")
        self.file.parent.chmod(0o755)
        L.settings_of(self.owner).chmod(0o666)
        self.refused("could have been changed by another user")
        L.settings_of(self.owner).chmod(0o644)
        with mock.patch.object(L.os, "getuid", return_value=os.getuid() + 1), self.assertRaises(L.NotLocked):
            L.token_in(self.file)
        self.assertEqual(L.token_in(self.file), TOKEN)

    def test_a_link_or_something_else_in_its_place_is_not_used(self):
        real = self.file.with_name("real")
        self.file.rename(real)
        for make in (lambda: self.file.symlink_to(real), lambda: os.link(str(real), str(self.file)), lambda: os.mkfifo(str(self.file), 0o600)):
            make()
            self.refused("its token file is")
            self.file.unlink()
        self.file.mkdir(mode=0o700)
        self.refused("its token file is")

    def test_a_damaged_token_is_not_used(self):
        for text in ("", "short", TOKEN + " " + TOKEN, TOKEN + "\n" + TOKEN, TOKEN + "\u00e9", "x" * 2001, " " * 4040 + TOKEN + TOKEN, TOKEN + " " * 4096 + "more"):
            self.file.write_text(text, encoding="utf-8")
            self.refused("damaged")

    def run_claude(self, script, timeout=30):
        """``ask`` with the real recipe, lock and sign-in, and a shell in Claude's place.  It cannot have children, so only what the shell does itself."""
        real, seen = L.recipe, {}

        def recipe(*a):
            command, *rest = real(*a)
            seen.update(command=command, env=rest[3], folder=a[2])
            return (["/bin/bash", "-c", script], *rest)

        def profile(*a, **k):
            text = true_profile(*a, **k)
            seen.setdefault("locks", []).append(text)
            return text
        true_profile = L.profile
        with mock.patch.object(L, "recipe", recipe), mock.patch.object(L, "profile", profile):
            r = L.ask("claude", "/bin/bash", "the question", timeout, owner=self.owner)
        self.assertFalse(seen["folder"].exists())
        self.assertFalse(L.told({TOKEN}, json.dumps([r, seen["command"], seen["locks"]])))  # whatever happened
        return r, seen

    SAY = "say() { echo \"{\\\"result\\\": \\\"$1\\\"}\"; }; "

    def test_it_gets_the_token_and_an_empty_home_and_nothing_else_of_the_persons(self):
        r, seen = self.run_claude(self.SAY + "[ ${#%s} = %d ] && say \"yes $HOME $CLAUDE_CONFIG_DIR\"" % (L.VARIABLE, len(TOKEN)))
        word, home, config = r["answer"].split()
        self.assertEqual((word, home, config), ("yes", str(seen["folder"] / "home"), str(seen["folder"] / "home/.claude")))
        self.assertFalse(r["signed_out"])
        for name in ("SecurityServer", "securityd", str(self.owner)):
            self.assertNotIn(name, "".join(seen["locks"]).replace(str(seen["folder"]), ""))

    def test_the_lock_closes_every_sign_in_and_the_keychain_program(self):
        closed = [self.file, self.owner / ".claude/.credentials.json", self.owner / ".claude.json", self.owner / "Library/Keychains/login.keychain-db"]
        self.assertEqual(L.other_sign_ins(self.owner)[:3], [closed[0], closed[2], closed[3]])
        self.assertIn(closed[1], L.other_sign_ins(self.owner))
        r, _ = self.run_claude(self.SAY + "n=; for f in %s; do read -r x < \"$f\" && n=$n-open || n=$n-shut; done; read -r x < /private/etc/hosts && n=$n-hosts; say $n" % " ".join("'%s'" % p for p in closed))
        self.assertEqual(r["answer"], "-shut" * 4 + "-hosts")
        self.assertEqual(r["stderr"].count("Operation not permitted"), 4)
        for start in ("exec /usr/bin/security help", "exec /usr/bin/true"):
            r, _ = self.run_claude(start)
            self.assertNotEqual(r["exit"], 0)
            self.assertIn("Operation not permitted", r["stderr"])

    def test_a_sign_in_that_the_lock_leaves_open_stops_it(self):
        true_profile = L.profile
        for path in L.other_sign_ins(self.owner)[:4]:
            with self.subTest(path=path.name), mock.patch.object(L, "profile", lambda *a, path=path, **k: true_profile(*a, **k) + '\n(allow file-read-data (literal "%s"))' % path), \
                    mock.patch.object(L.subprocess, "run", self.run_beside()), mock.patch.object(L.subprocess, "Popen", side_effect=AssertionError("it was started")):
                self.assertRaisesRegex(L.NotLocked, "did not hold", L.ask, "claude", "/bin/bash", "x", owner=self.owner)

    @staticmethod
    def run_beside():
        """``subprocess.run`` uses ``Popen`` itself; so for the lock's own tries the true one."""
        true_run = subprocess.run

        def run(*a, **k):
            with mock.patch.object(L.subprocess, "Popen", POPEN):
                return true_run(*a, **k)
        return run

    def test_the_other_sign_ins_are_never_read_here_either(self):
        others, opened = {str(p) for p in L.other_sign_ins(self.owner)[1:]}, []
        sys.addaudithook(lambda event, args: opened.append(str(args[0])) if event == "open" and str(self.owner) in str(args[0]) else None)  # every file that Python opens
        self.assertEqual(self.run_claude(self.SAY + "say hi")[0]["answer"], "hi")
        self.assertIn(str(self.file), opened)
        self.assertFalse(others & set(opened))

    def test_a_piece_of_the_token_in_an_answer_an_error_or_an_address_throws_it_all_away(self):
        t = "$" + L.VARIABLE
        for script in ("say \"%s\"" % t, "say hi; echo \"%s\" >&2" % t, "say \"${%s:9:14}\"" % L.VARIABLE, "say hi; exec 3<>/dev/tcp/127.0.0.1/${https_proxy##*:}; printf 'CONNECT %%s:443 HTTP/1.1\\r\\n\\r\\n' \"%s\" >&3; read -r x <&3" % t,
                       "say hi; exec 3<>/dev/tcp/127.0.0.1/${https_proxy##*:}; printf 'CONNECT %%s:443 HTTP/1.1\\r\\n\\r\\n' \"${%s:14:20}\" >&3; read -r x <&3" % L.VARIABLE,
                       "echo \"{\\\"is_error\\\": true, \\\"api_error_status\\\": 401, \\\"result\\\": \\\"%s\\\"}\"; exit 1" % t):
            r, _ = self.run_claude(self.SAY + script)
            self.assertEqual((r["answer"], r["stdout"], r["refused"], r["tools"]), ("", "", [], True), script)

    def test_a_token_that_is_replaced_meanwhile_is_still_found(self):
        true_leaks = L.leaks

        def leaks(*a):
            self.file.write_text("x" * 60)
            return true_leaks(*a)
        with mock.patch.object(L, "leaks", leaks):
            self.assertEqual(self.run_claude(self.SAY + "say \"$%s\"" % L.VARIABLE)[0]["stdout"], "")

    def test_a_refusal_is_reported_and_a_late_answer_is_not_one(self):
        no = "echo '{\"is_error\": true, \"api_error_status\": 401, \"result\": \"API Error: 401\"}'; "
        r, _ = self.run_claude(no + "exit 1")
        self.assertEqual((r["signed_out"], r["timeout"], r["answer"]), (True, False, ""))
        r, _ = self.run_claude(no + "while :; do :; done", 1)
        self.assertEqual((r["signed_out"], r["timeout"]), (False, True))


if __name__ == "__main__":
    unittest.main()
