"""Behavioral tests with disposable kits, a scratch home and simulated agent responses."""
import contextlib
import datetime as dt
import importlib.util
import io
import json
import os
from pathlib import Path
import plistlib
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/propagate.py"
spec = importlib.util.spec_from_file_location("propagate_under_test", SCRIPT)
p = importlib.util.module_from_spec(spec)
spec.loader.exec_module(p)

AGENTS_HERE = {"codex": "/fixture/bin/codex", "claude": "/fixture/bin/claude"}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(os.path.realpath(self.tmp.name))
        self.kit = self.root / "kit with spaces"
        skill = self.kit / "skills/demo"
        (skill / "tests").mkdir(parents=True)
        (skill / "SKILL.md").write_text("---\nname: demo\ndescription: fixture\n---\nFixture instructions\n")
        (skill / "tests/test_one.py").write_text("import unittest\nclass T(unittest.TestCase):\n def test_x(self): self.assertTrue(True)\n")
        (self.kit / "kit.py").write_text("# retire=not bool(a.only or a.names)\n")
        (self.kit / "wiring").mkdir()
        (self.kit / "wiring/rule.md").write_text("fixture rule")
        self.home = self.root / "home"
        self.set_host("m1")
        home = patch.object(Path, "home", return_value=self.home)
        home.start()
        self.addCleanup(home.stop)
        self.state = self.root / "state"
        self.local = {"kit": str(self.kit), "agents": dict(AGENTS_HERE), "schedule": "03:00"}

    def set_host(self, tag):
        f = self.home / ".config/thread-handoff/host"
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(tag + "\n")

    def publish(self, source="m1/claude"):
        return p.publish(self.kit, "demo", source, "fixture tests actually passed")

    def nightly(self, run, **kw):
        lines = []
        ok = p.nightly(self.kit, kw.pop("local", self.local), self.state, run=run, say=lines.append, **kw)
        return ok, lines

    def passing(self, calls):
        def run(job, state):
            calls.append("%s/%s" % (job["machine"]["tag"], job["agent"]))
            return {"job": job["job"], "attempt": job["attempt"], "host": job["machine"]["id"], "agent": job["agent"],
                    "skill": job["skill"], "fingerprint": job["package"]["fingerprint"], "at": p.stamp(), "state": "passed"}
        return run

    def failing(self, calls):
        def run(job, state):
            r = self.passing(calls)(job, state)
            r.update(state="failed", error="fixture check failed")
            return r
        return run

    def receipts(self, rid):
        return sorted(x.name for x in (self.kit / "rollouts/receipts" / rid).glob("*.json"))


class PinningTests(Base):
    def test_installer_and_wiring_pinned_unrelated_skills_excluded(self):
        before = p.package(self.kit, "demo")
        (self.kit / "skills/unrelated").mkdir()
        (self.kit / "skills/unrelated/file").write_text("unrelated")
        self.assertEqual(before, p.package(self.kit, "demo"))
        (self.kit / "wiring/rule.md").write_text("changed rule")
        self.assertNotEqual(before, p.package(self.kit, "demo"))

    def test_caches_and_pyc_ignored(self):
        before = p.package(self.kit, "demo")
        cache = self.kit / "skills/demo/__pycache__"
        cache.mkdir()
        (cache / "cache.pyc").write_bytes(b"ignored")
        self.assertEqual(before, p.package(self.kit, "demo"))

    def test_bad_recipe_paths_and_zero_checks_refused(self):
        recipe = self.kit / "skills/demo/propagation.json"
        for value in ("../kit.py", "/tmp/file.py", "tests\\bad.py"):
            p.save(recipe, {"checks": [{"kind": "script", "path": value}]})
            with self.assertRaises(ValueError):
                p.recipe_for(self.kit, "demo")
        p.save(recipe, {"checks": []})
        with self.assertRaises(ValueError):
            p.recipe_for(self.kit, "demo")

    @unittest.skipIf(os.name == "nt", "POSIX symlink test; no Windows privilege assumptions")
    def test_nested_symlink_cannot_escape(self):
        (self.kit / "skills/demo/escape").symlink_to(self.root, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "symlinks"):
            p.package(self.kit, "demo")

    def test_no_ssh_transport_remains(self):
        for gone in ("remote_argv", "dispatch", "run_batch", "have_terminal", "config_for"):
            self.assertFalse(hasattr(p, gone), gone)
        for command in (["start", "demo"], ["run", "x"], ["receive"]):
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                p.main(command)


class PublishTests(Base):
    def test_publish_pins_package_recipe_and_source(self):
        request = self.publish()
        path = self.kit / "rollouts/requests" / (request["id"] + ".json")
        self.assertEqual(p.read(path), request)
        self.assertEqual(request["package"], p.package(self.kit, "demo"))
        self.assertEqual(request["recipe"], p.recipe_for(self.kit, "demo"))
        self.assertEqual(request["source"], "m1/claude")
        self.assertEqual([r["id"] for r in p.requests(self.kit)], [request["id"]])

    def test_publish_refuses_other_host_unknown_agent_and_untested(self):
        with self.assertRaisesRegex(ValueError, "this Mac is m1"):
            self.publish("m2/claude")
        with self.assertRaises(ValueError):
            self.publish("m1/gemini")
        with self.assertRaisesRegex(ValueError, "untested"):
            p.publish(self.kit, "demo", "m1/claude", "   ")
        (self.home / ".config/thread-handoff/host").unlink()
        with self.assertRaisesRegex(ValueError, "host tag"):
            self.publish()

    def test_conflicted_copies_and_partial_files_ignored(self):
        request = self.publish()
        folder = self.kit / "rollouts/requests"
        shutil.copy(str(folder / (request["id"] + ".json")), str(folder / (request["id"] + " (conflicted copy).json")))
        (folder / "20990101T000000Z-demo-broken.json").write_text("{not json")
        self.assertEqual([r["id"] for r in p.requests(self.kit)], [request["id"]])


class NightlyTests(Base):
    def test_each_agent_except_source_then_other_mac_then_no_repeats(self):
        request, calls = self.publish(), []
        ok, lines = self.nightly(self.passing(calls))
        self.assertTrue(ok)
        self.assertEqual(calls, ["m1/codex"])
        self.assertTrue(any("m1/claude: source" in x for x in lines))
        self.set_host("m2")
        self.nightly(self.passing(calls))
        self.assertEqual(calls, ["m1/codex", "m2/codex", "m2/claude"])
        self.nightly(self.passing(calls))
        self.assertEqual(len(calls), 3)
        self.assertEqual(len(self.receipts(request["id"])), 3)
        beat = p.read(self.kit / "rollouts/hosts/m2.json")
        self.assertEqual([r["outcome"] for r in beat["results"] if r["agent"] in ("codex", "claude")],
                         ["passed", "passed"])
        self.assertTrue(any(r["agent"] == "antigravity" and "skipped" in r["outcome"] for r in beat["results"]))

    def test_failure_is_recorded_and_retried_only_on_request(self):
        request, calls = self.publish(), []
        ok, lines = self.nightly(self.failing(calls))
        self.assertFalse(ok)
        self.assertTrue(any("failed: fixture check failed" in x for x in lines))
        self.nightly(self.passing(calls))
        self.assertEqual(calls, ["m1/codex"])
        ok, _ = self.nightly(self.passing(calls), retry_failed=True)
        self.assertTrue(ok)
        self.assertEqual(calls, ["m1/codex", "m1/codex"])
        self.assertEqual(p.receipts(self.kit, request["id"])["m1/codex"]["state"], "passed")

    def test_waits_while_kit_differs_from_published_bytes(self):
        request = self.publish()
        (self.kit / "skills/demo/SKILL.md").write_text("edited after publishing, untested")
        ok, lines = self.nightly(lambda job, state: self.fail("must not verify drifted files"))
        self.assertTrue(ok)
        self.assertTrue(any("waiting: kit files differ" in x for x in lines))
        self.assertEqual(self.receipts(request["id"]), [])

    def test_missing_agent_is_skipped(self):
        self.publish("m1/codex")
        calls = []
        ok, lines = self.nightly(self.passing(calls), local=dict(self.local, agents={"codex": AGENTS_HERE["codex"], "claude": None}))
        self.assertEqual(calls, [])
        self.assertTrue(any("skipped: claude is not installed" in x for x in lines))

    def test_only_the_latest_request_per_skill_runs(self):
        old = self.publish()
        new = self.publish()
        self.assertGreater((new["created"], new["id"]), (old["created"], old["id"]))
        seen = []
        self.nightly(lambda job, state: seen.append(job["job"]) or self.passing([])(job, state))
        self.assertEqual(seen, [new["id"]])

    def test_interrupted_attempt_needs_explicit_retry(self):
        request = self.publish()
        attempt = self.state / "jobs" / request["id"] / "deadbeef"
        p.save(attempt / "agent.json", {"agent": "codex"})
        p.save(attempt / "started.json", {})
        ok, lines = self.nightly(lambda job, state: self.fail("interrupted attempt must not rerun silently"))
        self.assertTrue(any("interrupted" in x for x in lines))
        calls = []
        self.nightly(self.passing(calls), retry_failed=True)
        self.assertEqual(calls, ["m1/codex"])

    def test_worker_exception_becomes_a_failed_receipt(self):
        request = self.publish()
        def boom(job, state):
            raise ValueError("Busy or interrupted job")
        ok, _ = self.nightly(boom)
        self.assertFalse(ok)
        self.assertEqual(p.receipts(self.kit, request["id"])["m1/codex"]["error"], "Busy or interrupted job")

    def test_dry_run_changes_nothing(self):
        request = self.publish()
        ok, lines = self.nightly(lambda job, state: self.fail("dry run verified"), dry_run=True)
        self.assertTrue(any("would verify" in x for x in lines))
        self.assertFalse((self.kit / "rollouts/hosts").exists())
        self.assertEqual(self.receipts(request["id"]), [])

    def test_concurrent_nightly_refused(self):
        self.publish()
        with p.lock(self.state / "nightly.lock", {"other": True}):
            with self.assertRaisesRegex(ValueError, "Busy"):
                self.nightly(self.passing([]))


class DifferenceTests(Base):
    def setUp(self):
        super().setUp()
        self.source = self.kit / "skills/demo"

    def install(self, link=False):
        place = self.source if link else self.home / ".agents/skills/demo"
        if not link:
            shutil.copytree(str(self.source), str(place))
        for a in ("codex", "claude"):
            d = p.discovery_path(a, "demo")
            d.parent.mkdir(parents=True, exist_ok=True)
            d.symlink_to(place)
        return place

    def edit(self, place, text="edited\n"):
        with (place / "SKILL.md").open("a") as f:
            f.write(text)

    def found(self, only=None):
        return [what for _, what in p.differences(self.kit, only)]

    def test_nothing_to_say_when_all_is_as_published(self):
        self.install()
        self.assertEqual(self.found(), [])                      # never published, and the same as the source
        self.publish()
        self.assertEqual(self.found(), [])

    def test_an_edited_copy_and_an_edited_source_are_told_apart(self):
        place = self.install()
        self.publish()
        self.edit(place)
        self.assertEqual(self.found(), ["for codex/claude, the installed copy is not the published version: SKILL.md"])
        self.edit(self.source)
        source, copy = self.found()
        self.assertIn("the kit's source is not the published version", source)
        self.assertIn("but the same as the kit's source: SKILL.md", copy)

    def test_a_linked_skill_reports_an_unpublished_edit(self):
        self.install(link=True)
        self.publish()
        self.assertEqual(self.found(), [])
        self.edit(self.source)
        self.assertIn("linked to the kit, so the unpublished source is in use here", self.found()[1])

    def test_a_skill_that_was_never_published_is_compared_with_the_source(self):
        (self.install() / "extra.md").write_text("x")
        self.assertEqual(self.found(), ["for codex/claude, the installed copy differs from the kit's source, which was never published: extra.md"])
        self.assertEqual(self.found(["other"]), [])

    def test_one_that_cannot_be_read_does_not_stop_the_others(self):
        (self.install() / "SKILL.md").unlink()
        self.publish()
        other = self.kit / "rollouts/requests/20990101T000000Z-odd-1.json"
        p.save(other, {"schema": 2, "id": other.stem, "created": "2099", "skill": "odd", "source": "m1/claude"})
        self.assertEqual([n for n, w in p.differences(self.kit) if "could not be compared" in w], ["demo", "odd"])

    def test_a_retired_skill_that_is_still_here(self):
        self.install()
        r = self.publish()
        r = dict(r, kind="retire", id=r["id"] + "-retire", created="2099")
        p.save(self.kit / "rollouts/requests" / (r["id"] + ".json"), r)
        self.assertEqual(self.found(), ["for codex/claude/antigravity, it was retired but is still installed here"])
        for a in ("codex", "claude"):
            p.discovery_path(a, "demo").unlink()
        shutil.rmtree(str(self.home / ".agents/skills/demo"))
        self.assertEqual(self.found(), [])
        for text in ("{not json", '{"hooks": ["x"]}', '{"hooks": {"Stop": [{"hooks": [{"command": "x", "args": null}]}]}}'):
            for f in (".codex/hooks.json", ".claude/settings.json"):
                (self.home / f).write_text(text)
            self.assertEqual(self.found(), [], text)

    def test_a_copy_for_an_agent_that_is_no_longer_enabled_and_a_broken_link(self):
        place = self.install()
        (self.kit / "kit.py").write_text('AGENTS_FOR = {"demo": ("codex",)}\n')
        self.publish("m1/codex")
        p.discovery_path("claude", "demo").unlink()
        shutil.copytree(str(place), str(p.discovery_path("claude", "demo")))
        self.edit(p.discovery_path("claude", "demo"))
        self.assertEqual(self.found(), ["for claude, the installed copy is not the published version: SKILL.md"])
        shutil.rmtree(str(place))
        self.assertIn("for codex, the link to it leads nowhere", self.found())

    def test_a_run_for_one_skill_still_reports_them_all(self):
        self.edit(self.install())
        self.nightly(self.passing([]), only=["other"])
        self.assertEqual([d["skill"] for d in p.heartbeats(self.kit)["m1"]["differences"]], ["demo"])

    def test_the_nightly_run_reports_and_changes_nothing(self):
        place = self.install()
        self.publish()
        self.edit(place, "work that exists nowhere else\n")
        files = lambda: {str(f): f.read_bytes() for d in (place, self.source) for f in d.rglob("*") if f.is_file()}
        before = files()
        ok, lines = self.nightly(self.passing([]))
        self.assertTrue(ok)
        self.assertEqual(files(), before)
        self.assertTrue(any(x.startswith("differs: demo: for codex/claude") for x in lines))
        self.assertEqual([d["skill"] for d in p.heartbeats(self.kit)["m1"]["differences"]], ["demo"])
        shown = []
        p.status(self.kit, say=shown.append)
        self.assertTrue(any("differs: demo: for codex/claude" in x for x in shown))
        with patch.object(p, "differences", side_effect=RuntimeError("x")):
            ok, lines = self.nightly(self.passing([]))
        self.assertTrue(ok)
        self.assertIn("differs: all: could not be compared: x", lines)


class StatusTests(Base):
    def test_status_shows_pairs_and_quiet_macs(self):
        request = self.publish()
        self.nightly(self.passing([]))
        old = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=3)).isoformat()
        p.save(self.kit / "rollouts/hosts/m3.json", {"tag": "m3", "started": old, "finished": old, "schedule": "03:00"})
        p.save(self.kit / "rollouts/hosts/m4.json", {"tag": "m4", "registered": p.stamp(), "schedule": "03:00"})
        lines = []
        p.status(self.kit, say=lines.append)
        text = "\n".join(lines)
        self.assertIn(request["id"], text)
        self.assertIn("m1/claude          source", text)
        self.assertIn("m1/codex           PASSED", text)
        self.assertIn("m3/codex           not yet run", text)
        self.assertIn("LAST NIGHTLY RUN", text)
        self.assertIn("no nightly run yet", text)

    def test_status_without_rollouts(self):
        lines = []
        p.status(self.kit, say=lines.append)
        self.assertIn("No published rollouts", lines[0])


@unittest.skipIf(sys.platform != "darwin", "LaunchAgent schedule is macOS only")
class ScheduleTests(Base):
    def test_install_writes_3am_job_running_the_kit_copy_and_registers_the_mac(self):
        plist_path, log = self.root / "LaunchAgents/x.plist", self.root / "Logs/x.log"
        loaded = []
        def fake_launchctl(*args):
            if args[0] == "bootstrap":
                loaded.append(True)
            if args[0] == "bootout":
                loaded.clear()
            return (0 if (args[0] != "print" or loaded) else 113), "state = running\n", ""
        script = self.kit / "skills/propagate/scripts/propagate.py"
        script.parent.mkdir(parents=True)
        script.write_text("# fixture\n")
        codex = self.root / "bin/codex"
        codex.parent.mkdir()
        codex.write_text("#!/bin/sh\n")
        codex.chmod(0o755)
        local = self.root / "local.json"
        with patch.object(p, "schedule_paths", return_value=(plist_path, log)), \
                patch.object(p, "launchctl", side_effect=fake_launchctl), \
                patch.object(p, "find_agent", side_effect=lambda a, g=None: str(codex) if a == "codex" else None), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            rc = p.main(["schedule", "install", "--kit", str(self.kit), "--local", str(local)])
        self.assertEqual(rc, 0, out.getvalue())
        plan = plistlib.loads(plist_path.read_bytes())
        self.assertEqual(plan["StartCalendarInterval"], {"Hour": 3, "Minute": 0})
        self.assertEqual(plan["ProgramArguments"][1:], [str(self.kit / "skills/propagate/scripts/propagate.py"), "nightly"])
        self.assertNotIn("ssh", json.dumps(plan))
        cfg = p.read(local)
        self.assertEqual(cfg["agents"], {"codex": str(codex), "claude": None, "antigravity": None})
        self.assertEqual(cfg["schedule"], "03:00")
        beat = p.read(self.kit / "rollouts/hosts/m1.json")
        self.assertEqual(beat["schedule"], "03:00")
        self.assertIn("registered", beat)

    @unittest.skipUnless(sys.platform == "darwin", "macOS access rules")
    def test_install_keeps_the_place_of_the_claude_token_and_not_the_token(self):
        token, local, claude = self.root / "keep/token", self.root / "local.json", self.root / "claude"
        script = self.kit / "skills/propagate/scripts/propagate.py"
        for f, text in ((token, "made-up-token-" + "Ab1_" * 12), (script, "# fixture\n"), (claude, "#!/bin/sh\n")):
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(text)
        plist_path, log = self.root / "LaunchAgents/x.plist", self.root / "Logs/x.log"

        def install(*more):
            with patch.object(p, "schedule_paths", return_value=(plist_path, log)), patch.object(p, "launchctl", return_value=(0, "", "")), \
                    patch.object(p, "find_agent", side_effect=lambda a, g=None: str(claude) if a == "claude" else None), \
                    contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(out):
                return p.main(["schedule", "install", "--kit", str(self.kit), "--local", str(local), *more]), out.getvalue()
        token.chmod(0o644)
        code, said = install("--claude-token", str(token))
        self.assertEqual((code, local.exists()), (2, False))
        self.assertIn("Claude has no sign-in", said)
        code, said = install()
        self.assertEqual(code, 0)
        self.assertIn("Claude has no sign-in", said)
        token.chmod(0o600)
        for more in (("--claude-token", str(token)), ()):  # a later install keeps it
            code, said = install(*more)
            self.assertEqual((code, p.read(local)["claude_token_file"]), (0, str(token)))
            self.assertNotIn("Claude has no sign-in", said)
        for f in [local, plist_path, *self.kit.rglob("*.json")]:
            self.assertNotIn("Ab1_Ab1_", f.read_text())
            self.assertNotIn(str(token), f.read_text() if f != local else "")

    def test_find_agent_keeps_the_launcher_symlink(self):
        real = self.root / "versions/9.9.9/claude"
        real.parent.mkdir(parents=True)
        real.write_text("#!/bin/sh\n")
        real.chmod(0o755)
        link = self.root / "bin/claude"
        link.parent.mkdir()
        link.symlink_to(real)
        with patch.dict(os.environ, {"PATH": str(link.parent)}):
            self.assertEqual(p.find_agent("claude"), str(link))

    def test_find_agent_rejects_non_executable(self):
        f = self.root / "notexec"
        f.write_text("x")
        with self.assertRaises(ValueError):
            p.find_agent("codex", str(f))


class WorkerTests(Base):
    def job(self):
        return {"job": "fixture-job", "attempt": "fixture-attempt", "agent": "claude", "skill": "demo",
                "machine": {"id": "m1", "tag": "m1", "kit": str(self.kit), "agents": {"codex": "codex", "claude": "claude"}},
                "package": p.package(self.kit, "demo"), "recipe": p.recipe_for(self.kit, "demo"), "tested": "fixture"}

    def test_exit_zero_not_sufficient_for_assessment(self):
        for answer, tools in (("looks good", False), ("{}", False), ('{"verdict": "passed"}', True)):
            self.assertRaises(ValueError, p.assessment, "claude", {"exit": 0, "timeout": False, "tools": tools, "answer": answer})

    def test_a_refused_sign_in_and_a_time_out_have_their_own_words(self):
        failed = {"exit": 1, "timeout": False, "tools": False, "answer": "", "signed_out": True}
        with self.assertRaisesRegex(ValueError, "^Claude's sign-in was refused or has expired$"):
            p.assessment("claude", failed)
        for other in (dict(failed, signed_out=False), dict(failed, signed_out=False, exit=None, timeout=True), {k: v for k, v in failed.items() if k != "signed_out"}):
            with self.assertRaisesRegex(ValueError, "^Native agent failed or timed out$"):
                p.assessment("claude", other)

    @unittest.skipUnless(sys.platform == "darwin", "macOS sandbox")
    def test_no_sign_in_becomes_a_receipt_that_says_so(self):
        job = self.job()

        def fake_bounded(argv, cwd, timeout, stdin=None, env=None):
            if "kit.py" in " ".join(argv[:2] and map(str, argv)):
                shutil.copytree(str(self.kit / "skills/demo"), str(self.home / ".agents/skills/demo"))
                link = self.home / ".claude/skills/demo"
                link.parent.mkdir(parents=True)
                link.symlink_to(self.home / ".agents/skills/demo")
            return {"argv": [], "exit": 0, "stdout": "", "stderr": "Ran 1 test", "timeout": False}
        with patch.object(p, "bounded", side_effect=fake_bounded), patch.object(p.locked_agent, "try_lock", side_effect=AssertionError("it went on")), patch.object(p.locked_agent, "checked", lambda x: Path(x)):
            result = p.worker(job, self.state)
        self.assertEqual((result["state"], result["error"]), ("failed", "Claude has no sign-in for nightly checks on this Mac"))

    def test_native_timeout_kills_only_owned_child(self):
        result = p.bounded([sys.executable, "-c", "import time; time.sleep(10)"], self.root, 0.1)
        self.assertTrue(result["timeout"])
        self.assertIsNone(result["exit"])
        self.assertEqual(p.bounded([sys.executable, "-c", "print('alive')"], self.root, 2)["stdout"].strip(), "alive")

    def test_busy_lock_refuses_without_removing_owner(self):
        path = self.root / "lock"
        with p.lock(path, {"job": "fixture"}):
            with self.assertRaisesRegex(ValueError, "Busy"):
                with p.lock(path, {"job": "other"}):
                    self.fail("occupied lock acquired")
            self.assertEqual(p.read(path / "owner.json")["job"], "fixture")
        self.assertFalse(path.exists())

    def test_worker_cached_receipt_and_interrupted_attempt(self):
        req = self.job()
        directory = self.state / "jobs" / req["job"] / req["attempt"]
        directory.mkdir(parents=True)
        (directory / "started.json").write_text("{}")
        with self.assertRaisesRegex(ValueError, "interrupted"):
            p.worker(req, self.state)
        receipt = {"state": "passed", "request_sha256": p.digest(req)}
        p.save(directory / "receipt.json", receipt)
        with patch.object(p, "bounded", side_effect=AssertionError("duplicate execution")):
            self.assertEqual(p.worker(req, self.state), receipt)
        req["tested"] = "different inputs"
        with self.assertRaisesRegex(ValueError, "different inputs"):
            p.worker(req, self.state)

    def test_worker_refuses_drifted_files_before_install(self):
        req = self.job()
        (self.kit / "skills/demo/SKILL.md").write_text("drifted")
        with patch.object(p, "bounded", side_effect=AssertionError("must not install")):
            receipt = p.worker(req, self.state)
        self.assertEqual(receipt["state"], "failed")
        self.assertIn("drift", receipt["error"])

    @unittest.skipIf(os.name == "nt", "Disposable POSIX discovery links; Windows installer tested on host")
    def test_worker_installs_only_selected_runs_checks_and_accepts_native_proof(self):
        req = self.job()
        calls = []
        def fake_native(argv, cwd, timeout, stdin=None, env=None):
            argv = [str(a) for a in argv]
            calls.append(argv)
            output = {"argv": argv, "exit": 0, "timeout": False, "stdout": "", "stderr": ""}
            if argv[1].endswith("kit.py"):
                self.assertEqual(argv[2:], ["--apply", "--only", "demo", "--replace", "demo"])
                installed = self.home / ".agents/skills/demo"
                shutil.copytree(str(self.kit / "skills/demo"), str(installed))
                link = self.home / ".claude/skills/demo"
                link.parent.mkdir(parents=True)
                link.symlink_to(installed, target_is_directory=True)
            elif argv[1:3] == ["-m", "unittest"]:
                output["stderr"] = "Ran 1 test in 0.01s\nOK\n"
            return output
        def fake_ask(agent, exe, prompt, timeout):
            calls.append([agent, exe])
            data = dict(host="m1", agent="claude", skill="demo", fingerprint=req["package"]["fingerprint"],
                        verdict="passed", summary="Fixture compatibility verified",
                        evidence=["one meaningful fixture test"], limitations=["fixture only"])
            return {"argv": [], "exit": 0, "timeout": False, "stdout": "", "stderr": "", "tools": False, "answer": json.dumps(data)}
        with patch.object(p, "bounded", side_effect=fake_native), patch.object(p.locked_agent, "ask", fake_ask):
            receipt = p.worker(req, self.state)
        self.assertEqual(receipt["state"], "passed", receipt.get("error"))
        self.assertEqual(len(calls), 3)
        self.assertEqual(receipt["verifier"], p.VERSION)
        self.assertTrue(Path(receipt["evidence"], "native.json").is_file())


class AntigravityPropagateTests(Base):
    def test_find_agent_maps_antigravity_to_agy(self):
        agy = self.root / "bin/agy"
        agy.parent.mkdir(parents=True, exist_ok=True)
        agy.write_text("#!/bin/sh\n")
        agy.chmod(0o755)
        with patch.dict(os.environ, {"PATH": str(agy.parent)}):
            self.assertEqual(p.find_agent("antigravity"), str(agy))

    def test_unknown_agent_raises_instead_of_claude_fallthrough(self):
        with self.assertRaises(ValueError):
            p.discovery_path("other", "demo")
        with self.assertRaises(ValueError):
            p.assessment("other", {"exit": 0, "timeout": False, "answer": "{}", "tools": False})

    def test_ineligible_skill_is_skipped_for_antigravity_and_claude(self):
        (self.kit / "kit.py").write_text(
            '# retire=not bool(a.only or a.names)\n'
            'AGENTS_FOR = {"demo": ("codex",)}\n'
            'ANTIGRAVITY_SKILLS = {"other-skill"}\n'
        )
        self.assertTrue(p.skill_eligible(self.kit, "demo", "codex"))
        self.assertFalse(p.skill_eligible(self.kit, "demo", "claude"))
        self.assertFalse(p.skill_eligible(self.kit, "demo", "antigravity"))
        self.publish("m1/codex")
        calls = []
        ok, lines = self.nightly(self.passing(calls),
                                 local=dict(self.local, agents={"codex": "/x/codex", "claude": "/x/claude", "antigravity": "/x/agy"}))
        self.assertTrue(ok)
        self.assertEqual(calls, [])
        self.assertTrue(any("m1/antigravity: skipped: demo is not enabled for antigravity" in l for l in lines))
        self.assertTrue(any("m1/claude: skipped: demo is not enabled for claude" in l for l in lines))

    def test_antigravity_assessment_needs_a_whole_answer_without_tools(self):
        payload = {"host": "m1", "agent": "antigravity", "skill": "demo", "fingerprint": "abc",
                   "verdict": "passed", "summary": "verified", "evidence": ["unittest ok"], "limitations": ["packet only"]}
        run = lambda **more: p.assessment("antigravity", dict({"exit": 0, "timeout": False, "tools": False, "answer": json.dumps(payload)}, **more))  # noqa: E731
        self.assertEqual(run(), payload)
        self.assertEqual(run(answer="```json\n%s\n```" % json.dumps(payload)), payload)
        for bad in ({"tools": True}, {"exit": 1}, {"timeout": True}, {"answer": ""}, {"answer": "passed"}, {"answer": "{}"}, {"answer": json.dumps(dict(payload, verdict="blocked"))}, {"answer": json.dumps(dict(payload, more=1))}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                run(**bad)

    @unittest.skipIf(os.name == "nt", "Disposable POSIX discovery links")
    def test_worker_antigravity_install_only_produces_installed_unassessed_not_passed(self):
        (self.home / ".gemini/config").mkdir(parents=True)
        req = {"job": "agy-install-only", "attempt": "att-1", "agent": "antigravity", "skill": "demo",
               "machine": {"id": "m1", "tag": "m1", "kit": str(self.kit), "agents": {"codex": "", "claude": "", "antigravity": ""}},
               "package": p.package(self.kit, "demo"), "recipe": p.recipe_for(self.kit, "demo"), "tested": "fixture"}
        calls = []
        def fake_bounded(argv, cwd, timeout, stdin=None, env=None):
            argv = [str(a) for a in argv]
            calls.append(argv)
            out = {"argv": argv, "exit": 0, "timeout": False, "stdout": "", "stderr": ""}
            if argv[1].endswith("kit.py"):
                installed = self.home / ".agents/skills/demo"
                shutil.copytree(str(self.kit / "skills/demo"), str(installed))
                link = self.home / ".gemini/config/skills/demo"
                link.parent.mkdir(parents=True, exist_ok=True)
                link.symlink_to(installed, target_is_directory=True)
            elif argv[1:3] == ["-m", "unittest"]:
                out["stderr"] = "Ran 1 test in 0.01s\nOK\n"
            return out
        with patch.object(p, "bounded", side_effect=fake_bounded):
            receipt = p.worker(req, self.state)
        self.assertEqual(receipt["state"], "installed-unassessed", receipt.get("error"))
        self.assertEqual(len(calls), 2)  # install + unittest only (no fake assessment)

        # Render status cleanly as INSTALLED-UNASSESSED (never PASSED)
        pub = self.publish("m1/claude")
        receipt["job"] = pub["id"]
        p.save(self.kit / "rollouts/receipts" / pub["id"] / "m1-antigravity-att1.json", receipt)
        lines = []
        p.status(self.kit, say=lines.append)
        text = "\n".join(lines)
        self.assertIn("INSTALLED-UNASSESSED", text)
        self.assertNotIn("m1/antigravity     PASSED", text)

    @unittest.skipIf(os.name == "nt", "Disposable POSIX discovery links")
    def test_worker_antigravity_with_agy_runs_locked_assessment_and_disables_hooks(self):
        req = {"job": "agy-full", "attempt": "att-1", "agent": "antigravity", "skill": "demo",
               "machine": {"id": "m1", "tag": "m1", "kit": str(self.kit),
                           "agents": {"codex": "", "claude": "", "antigravity": "/fixture/bin/agy"}},
               "package": p.package(self.kit, "demo"), "recipe": p.recipe_for(self.kit, "demo"), "tested": "fixture"}
        asked = []
        def fake_bounded(argv, cwd, timeout, stdin=None, env=None):
            argv = [str(a) for a in argv]
            out = {"argv": argv, "exit": 0, "timeout": False, "stdout": "", "stderr": ""}
            if argv[1].endswith("kit.py"):
                installed = self.home / ".agents/skills/demo"
                shutil.copytree(str(self.kit / "skills/demo"), str(installed))
                link = self.home / ".gemini/config/skills/demo"
                link.parent.mkdir(parents=True, exist_ok=True)
                link.symlink_to(installed, target_is_directory=True)
            elif argv[1:3] == ["-m", "unittest"]:
                out["stderr"] = "Ran 1 test in 0.01s\nOK\n"
            return out
        def fake_ask(agent, exe, prompt, timeout):
            asked.append((agent, exe))
            data = dict(host="m1", agent="antigravity", skill="demo", fingerprint=req["package"]["fingerprint"],
                        verdict="passed", summary="Fixture agy compatibility verified",
                        evidence=["unittest ok"], limitations=["fixture only"])
            return {"argv": [], "exit": 0, "timeout": False, "stdout": "", "stderr": "", "tools": False, "answer": json.dumps(data)}
        with patch.object(p, "bounded", side_effect=fake_bounded), patch.object(p.locked_agent, "ask", fake_ask):
            receipt = p.worker(req, self.state)
        self.assertEqual(receipt["state"], "passed", receipt.get("error"))
        self.assertEqual(asked, [("antigravity", "/fixture/bin/agy")])
        prompt_text = (Path(receipt["evidence"]) / "prompt.txt").read_text(encoding="utf-8")
        self.assertIn('"installed": ' + json.dumps(str(self.home / ".agents/skills/demo")), prompt_text)
        self.assertIn('"discovery_link": ' + json.dumps(str(self.home / ".gemini/config/skills/demo")), prompt_text)
        self.assertIn("you have no tools", prompt_text)

        def refused(*_):
            raise p.locked_agent.NotLocked("the lock did not hold")
        shutil.rmtree(str(self.home / ".agents/skills/demo"))
        (self.home / ".gemini/config/skills/demo").unlink()
        with patch.object(p, "bounded", side_effect=fake_bounded), patch.object(p.locked_agent, "ask", refused):
            receipt = p.worker(dict(req, attempt="att-2"), self.state)
        self.assertEqual((receipt["state"], receipt["error"]), ("failed", "the lock did not hold"))

    @unittest.skipIf(os.name == "nt", "Disposable POSIX discovery links")
    def test_nothing_in_a_recipe_starts_an_agent_unattended(self):
        for index, check in enumerate(({"kind": "adapter", "path": "scripts/verify_thread_handoff.py", "args": ["--executable", "{executable}"], "timeout": 9},
                                       {"kind": "script", "path": "SKILL.md", "args": ["{executable}"], "timeout": 9},
                                       {"kind": "script", "path": "SKILL.md", "args": ["--attended"], "timeout": 9})):
            req = {"job": "no-agent-%d" % index, "attempt": "att-1", "agent": "claude", "skill": "demo", "machine": {"id": "m1", "tag": "m1", "kit": str(self.kit), "agents": {"claude": "/x/claude"}},
                   "package": p.package(self.kit, "demo"), "recipe": {"checks": [check], "instructions": "x"}, "tested": "fixture"}
            ran = []

            def fake_bounded(argv, cwd, timeout, stdin=None, env=None):
                ran.append([str(x) for x in argv])
                installed, link = self.home / ".agents/skills/demo", self.home / ".claude/skills/demo"
                if not installed.exists():
                    shutil.copytree(str(self.kit / "skills/demo"), str(installed))
                    link.parent.mkdir(parents=True, exist_ok=True)
                    link.symlink_to(installed, target_is_directory=True)
                return {"argv": [str(x) for x in argv], "exit": 0, "timeout": False, "stdout": "", "stderr": ""}
            data = dict(host="m1", agent="claude", skill="demo", fingerprint=req["package"]["fingerprint"], verdict="passed", summary="x", evidence=["x"], limitations=[])
            with patch.object(p, "bounded", side_effect=fake_bounded), patch.object(p, "recipe_for", return_value=req["recipe"]), \
                    patch.object(p.locked_agent, "ask", return_value={"exit": 0, "timeout": False, "tools": False, "answer": json.dumps(data)}):
                receipt = p.worker(req, self.state)
            self.assertEqual(len(ran), 1, ran)  # only kit.py
            if check["kind"] == "adapter":
                self.assertEqual(receipt["state"], "passed", receipt.get("error"))
                self.assertEqual((receipt["state"], receipt["verification"]), ("passed", "recipe-checks-and-agent-assessment-native-workflow-not-tried"), receipt.get("error"))
                self.assertIn("--attended", receipt["not_run"])
            else:
                self.assertEqual((receipt["state"], receipt["error"]), ("failed", "A check may not start an agent itself"))

    def test_the_native_probe_refuses_without_a_person(self):
        script = Path(p.__file__).with_name("verify_thread_handoff.py")
        r = subprocess.run([sys.executable, "-B", str(script), "--host", "x", "--agent", "claude", "--evidence", str(self.root), "--executable", "/usr/bin/false"], capture_output=True, text=True)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("Not without a person", r.stderr)

    def test_nightly_auto_discovers_newly_installed_agy_and_persists_to_local_json(self):
        request, calls = self.publish("m1/claude"), []
        local_file = self.home / ".config/skill-propagate/local.json"
        p.save(local_file, self.local)
        fake_agy = self.root / "bin/agy"
        fake_agy.parent.mkdir(parents=True, exist_ok=True)
        fake_agy.write_text("#!/bin/sh\nexit 0\n")
        fake_agy.chmod(0o755)
        with patch.object(p, "find_agent", side_effect=lambda a, g=None: str(fake_agy) if a == "antigravity" else None):
            ok = p.nightly(self.kit, p.read(local_file), self.state, run=self.passing(calls),
                           say=lambda _: None, auto_discover=True, local_path=local_file)
        self.assertTrue(ok)
        self.assertIn("m1/antigravity", calls)
        self.assertEqual(p.read(local_file)["agents"]["antigravity"], str(fake_agy))



class RetireTests(Base):
    KIT_RETIRES = '# retire=not bool(a.only or a.names)\nRETIRED = {"demo": "gone"}\nap = ["--retire"]\n'

    def setUp(self):
        super().setUp()
        (self.kit / "kit.py").write_text(self.KIT_RETIRES)

    def retire(self):
        return p.publish_retire(self.kit, "demo", "kit.py --retire in a scratch HOME")

    def retiring(self, calls):
        def run(job, state):
            self.assertEqual(job["kind"], "retire")
            calls.append("%s/%s" % (job["machine"]["tag"], job["agent"]))
            return {"job": job["job"], "attempt": job["attempt"], "host": job["machine"]["id"], "agent": job["agent"],
                    "skill": job["skill"], "fingerprint": job["package"]["fingerprint"], "at": p.stamp(), "state": "retired"}
        return run

    def test_publish_refuses_a_skill_kit_does_not_retire_and_untested(self):
        (self.kit / "kit.py").write_text("# retire=not bool(a.only or a.names)\nRETIRED = {}\nap = ['--retire']\n")
        with self.assertRaisesRegex(ValueError, "RETIRED"):
            self.retire()
        (self.kit / "kit.py").write_text('RETIRED = {"demo": "gone"}\n')  # no --retire support
        with self.assertRaisesRegex(ValueError, "RETIRED"):
            self.retire()
        (self.kit / "kit.py").write_text(self.KIT_RETIRES)
        with self.assertRaisesRegex(ValueError, "untested"):
            p.publish_retire(self.kit, "demo", "  ")

    def test_publish_pins_only_kit_py(self):
        request = self.retire()
        self.assertEqual(request["kind"], "retire")
        self.assertEqual(list(request["package"]["files"]), ["kit.py"])
        self.assertEqual([r["id"] for r in p.requests(self.kit)], [request["id"]])

    def test_every_pair_retires_once_including_the_publishing_mac(self):
        request, calls = self.retire(), []
        ok, lines = self.nightly(self.retiring(calls), local=dict(self.local, agents={}))
        self.assertTrue(ok)
        self.assertEqual(calls, ["m1/codex", "m1/claude", "m1/antigravity"])
        self.nightly(self.retiring(calls))
        self.assertEqual(len(calls), 3)
        self.set_host("m2")
        self.nightly(self.retiring(calls))
        self.assertEqual(len(calls), 6)
        self.assertEqual(len(self.receipts(request["id"])), 6)
        beat = p.read(self.kit / "rollouts/hosts/m2.json")
        self.assertEqual({r["outcome"] for r in beat["results"]}, {"retired"})

    def test_retire_supersedes_the_install_request(self):
        install = self.publish()
        retire = self.retire()
        seen = []
        self.nightly(lambda job, state: seen.append((job["job"], job.get("kind"))) or self.retiring([])(job, state))
        self.assertEqual(set(seen), {(retire["id"], "retire")})
        self.assertNotIn(install["id"], [j for j, _ in seen])

    def test_waits_while_kit_py_differs_and_failures_retry_only_on_request(self):
        request = self.retire()
        (self.kit / "kit.py").write_text(self.KIT_RETIRES + "# edited after publishing\n")
        ok, lines = self.nightly(lambda job, state: self.fail("must not retire with drifted kit.py"))
        self.assertTrue(ok)
        self.assertTrue(any("waiting: kit.py differs" in x for x in lines))
        (self.kit / "kit.py").write_text(self.KIT_RETIRES)
        calls = []
        def failing(job, state):
            r = self.retiring(calls)(job, state)
            r.update(state="failed", error="Still present")
            return r
        ok, lines = self.nightly(failing)
        self.assertFalse(ok)
        self.nightly(self.retiring(calls))
        self.assertEqual(len(calls), 3)
        ok, _ = self.nightly(self.retiring(calls), retry_failed=True)
        self.assertTrue(ok)
        self.assertEqual(len(calls), 6)

    def test_dry_run_changes_nothing(self):
        request = self.retire()
        ok, lines = self.nightly(lambda job, state: self.fail("dry run must not retire"), dry_run=True)
        self.assertTrue(any("would retire" in x for x in lines))
        self.assertEqual(self.receipts(request["id"]), [])

    def job(self, agent="claude"):
        return {"job": "fixture-retire", "attempt": "a1", "agent": agent, "skill": "demo", "kind": "retire",
                "machine": {"id": "m1", "tag": "m1", "kit": str(self.kit), "agents": {}},
                "package": p.retire_package(self.kit)}

    def install_fixture(self):
        installed = self.home / ".agents/skills/demo"
        shutil.copytree(str(self.kit / "skills/demo"), str(installed))
        link = self.home / ".claude/skills/demo"
        link.parent.mkdir(parents=True)
        link.symlink_to(installed, target_is_directory=True)
        hook = {"type": "command", "command": "python3 $HOME/.agents/skills/demo/scripts/x.py hook"}
        other = {"type": "command", "command": "python3 $HOME/.agents/skills/thread-handoff/scripts/thread_hook.py"}
        settings = {"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [other, hook]}]},
                    "permissions": {"allow": ["Bash(python3 ~/.agents/skills/demo/scripts/x.py:*)"]}}
        p.save(self.home / ".claude/settings.json", settings)
        return installed, link, settings, other

    @unittest.skipIf(os.name == "nt", "Disposable POSIX discovery links")
    def test_worker_runs_kit_retire_and_checks_absence(self):
        installed, link, settings, other = self.install_fixture()
        def fake_kit(argv, cwd, timeout, stdin=None, env=None):
            argv = [str(a) for a in argv]
            self.assertTrue(argv[1].endswith("kit.py"))
            self.assertEqual(argv[2:], ["--retire", "demo", "--apply"])
            link.unlink()
            shutil.rmtree(str(installed))
            p.save(self.home / ".claude/settings.json", dict(settings, hooks={"PreToolUse": [{"matcher": "Bash", "hooks": [other]}]}))
            return {"argv": argv, "exit": 0, "timeout": False, "stdout": "applied.", "stderr": ""}
        with patch.object(p, "bounded", side_effect=fake_kit):
            receipt = p.retire_worker(self.job(), self.state)
        self.assertEqual(receipt["state"], "retired", receipt.get("error"))
        self.assertTrue(any("hook" in x for x in receipt["removed"]))
        self.assertEqual(p.leftovers("demo", "claude"), [], "a permission rule naming the path is not a leftover")

    @unittest.skipIf(os.name == "nt", "Disposable POSIX discovery links")
    def test_worker_fails_when_a_hook_survives(self):
        installed, link, settings, other = self.install_fixture()
        def partial(argv, cwd, timeout, stdin=None, env=None):
            link.unlink()
            shutil.rmtree(str(installed))
            return {"argv": [str(a) for a in argv], "exit": 0, "timeout": False, "stdout": "", "stderr": ""}
        with patch.object(p, "bounded", side_effect=partial):
            receipt = p.retire_worker(self.job(), self.state)
        self.assertEqual(receipt["state"], "failed")
        self.assertIn("Still present", receipt["error"])
        self.assertIn("hook", receipt["error"])

    def test_worker_refuses_drifted_kit_before_running(self):
        job = self.job()
        (self.kit / "kit.py").write_text(self.KIT_RETIRES + "# drift\n")
        with patch.object(p, "bounded", side_effect=AssertionError("must not run kit.py")):
            receipt = p.retire_worker(job, self.state)
        self.assertEqual(receipt["state"], "failed")
        self.assertIn("drift", receipt["error"])

    def test_status_shows_retired_pairs(self):
        request = self.retire()
        self.nightly(self.retiring([]))
        lines = []
        p.status(self.kit, say=lines.append)
        text = "\n".join(lines)
        self.assertIn("RETIRE", text)
        self.assertIn("m1/claude", text)
        self.assertIn("RETIRED at", text)
        self.assertNotIn("source (tested", text)

    def test_cli_retire_publishes(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = p.main(["retire", "demo", "--tested", "scratch HOME run", "--kit", str(self.kit)])
        self.assertEqual(code, 0)
        self.assertIn("retire demo", out.getvalue())

if __name__ == "__main__":
    unittest.main()
