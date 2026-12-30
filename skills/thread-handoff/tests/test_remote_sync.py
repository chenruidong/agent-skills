"""Gate 7 tests for remote_sync.py, against a fake remote (the same inline helper run on a second local root).

Covers: seed + idempotent re-run, HPC entry and new HPC thread coming up, foreign remote files staying put,
collision stop before any transfer, exclusions (conflicted copy, _quarantine, _legacy, dotfiles, zero-byte,
data dirs outside threads/), Windows-invalid names, unknown project, placeholders (macOS), concurrent runs,
and fast transport failure.
"""
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCRIPTS = HERE.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))
import threadstore as ts  # noqa: E402

PY = sys.executable


def tree(root: Path) -> dict:
    out = {}
    for p in sorted(root.rglob("*")):
        if p.is_file():
            out[p.relative_to(root).as_posix()] = hashlib.sha256(p.read_bytes()).hexdigest()
    return out


class SyncBase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="hpcsync-"))
        self.local = self.tmp / "Dropbox" / "Alice"
        self.remote = self.tmp / "hpc-home" / "threads"
        for p in ("demo", "hpc"):
            (self.local / "projects" / p / "threads").mkdir(parents=True)
        for p in ("demo", "hpc"):    # every project store has a README (Phase 3), so the mirror gets the dir
            (self.local / "projects" / p / "threads" / "README.md").write_text("store readme\n", encoding="utf-8")
        self.env_backup = dict(os.environ)
        home = self.tmp / "home"
        home.mkdir()
        os.environ.update({"HOME": str(home), "USERPROFILE": str(home), "DROPBOX_ROOT": str(self.local),
                           "HOST_TAG": "workstation", "THREAD_HANDOFF_AGENT": "claude-code"})
        for k in ("THREAD_PROJECT", "THREAD_STORE_ROOT", "THREAD_DEFAULT_PROJECT", "THREAD_HOST_TAG"):
            os.environ.pop(k, None)
        self.mac = ts.Store(self.local / "projects" / "demo" / "threads", "demo", "test")
        self.th = self.mac.new_thread("Mac work", "mac-work", "workstation", "claude-code")
        self.th.write_entry("plan", "# Mac work\n", "workstation", "claude-code")

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.env_backup)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def sync(self, *extra, remote="local"):
        cmd = [PY, str(SCRIPTS / "remote_sync.py"), "sync", "--remote", remote, "--remote-root", str(self.remote),
               "--root", str(self.local), "--remote-cache", str(self.tmp / "rcache.json"),
               "--local-cache", str(self.tmp / "lcache.json"), "--log", str(self.tmp / "sync.log"), "--json", *extra]
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
        try:
            out = json.loads(p.stdout)
        except ValueError:
            self.fail(f"no JSON from hpc_sync: rc={p.returncode} {p.stdout} {p.stderr}")
        return p.returncode, out

    def rstore(self, project="demo"):
        return ts.Store(self.remote / "projects" / project / "threads", project, "test")

    def rthread(self):
        return ts.Thread(self.remote / "projects" / "demo" / "threads" / self.th.id)


class TestSync(SyncBase):
    def test_seed_then_noop(self):
        rc, out = self.sync()
        self.assertEqual((rc, out["result"]), (0, "ok"))
        self.assertEqual(len(out["down_published"]), 4)          # 2 READMEs, thread.json, plan entry
        self.assertEqual(tree(self.remote), tree(self.local))
        for _ in range(2):
            rc, out = self.sync()
            self.assertEqual(rc, 0)
            self.assertEqual(out["down_published"] + out["up_published"] + out["down_same"] + out["up_same"], [])

    def test_hpc_entry_comes_up_and_nothing_else_changes(self):
        self.sync()
        before = tree(self.local)
        e = self.rthread().write_entry("log", "- ran on a compute node\n", "hpc", "codex")
        rc, out = self.sync()
        rel = e.relative_to(self.remote).as_posix()
        self.assertEqual((rc, out["up_published"]), (0, [rel]))
        after = tree(self.local)
        self.assertEqual(set(after) - set(before), {rel})
        self.assertTrue(all(after[k] == v for k, v in before.items()))     # nothing existing changed
        self.assertIn("ran on a compute node", (self.local / rel).read_text(encoding="utf-8"))
        rc, out = self.sync()
        self.assertEqual(out["up_published"] + out["down_published"], [])

    def test_new_hpc_thread_comes_up(self):
        self.sync()
        th = self.rstore("hpc").new_thread("Cluster job", "cluster-job", "hpc", "claude-code")
        th.write_entry("plan", "# Cluster job\n", "hpc", "claude-code")
        (th.path / "work").mkdir()
        (th.path / "work" / "notes.txt").write_text("attachment\n", encoding="utf-8")
        rc, out = self.sync()
        self.assertEqual(rc, 0)
        self.assertEqual(len(out["up_published"]), 3)
        local_th = ts.Thread(self.local / "projects" / "hpc" / "threads" / th.id)
        self.assertEqual(local_th.meta()["created_host"], "hpc")

    def test_requests_go_down_and_hpc_requests_come_up(self):
        rec = {"id": "0123abcd", "utc": "20261216T120000Z", "ns": 1, "chars": 7, "sha256": "a" * 64,
               "session": "s", "text": "hello\r\n"}
        mac_req = self.th.write_request(rec, "workstation", "claude-code")
        rc, out = self.sync()
        rel = mac_req.relative_to(self.local).as_posix()
        self.assertEqual(rc, 0)
        self.assertEqual((self.remote / rel).read_bytes(), mac_req.read_bytes())
        hpc_req = self.rthread().write_request(dict(rec, id="89abcdef"), "hpc", "codex")
        stray = self.rthread().write_request(dict(rec, id="deadbeef"), "workstation", "codex")   # wrong tag on HPC
        rc, out = self.sync()
        self.assertEqual((rc, out["up_published"]), (0, [hpc_req.relative_to(self.remote).as_posix()]))
        self.assertIn(stray.relative_to(self.remote).as_posix(), out["not_uploaded"])

    def test_foreign_remote_file_stays_remote(self):
        self.sync()
        stray = self.rthread().write_entry("log", "- written on hpc under the wrong tag\n", "workstation", "codex")
        rel = stray.relative_to(self.remote).as_posix()
        rc, out = self.sync()
        self.assertEqual(rc, 0)
        self.assertIn(rel, out["not_uploaded"])
        self.assertFalse((self.local / rel).exists())

    def test_collision_stops_before_any_transfer(self):
        self.sync()
        target = next((self.remote / "projects" / "demo" / "threads" / self.th.id / "entries").iterdir())
        target.write_text("tampered\n", encoding="utf-8")
        up = self.rthread().write_entry("log", "- should not come up yet\n", "hpc", "codex")
        down = self.th.write_entry("log", "- should not go down yet\n", "workstation", "claude-code")
        rc, out = self.sync()
        self.assertEqual((rc, out["result"]), (2, "collision"))
        self.assertEqual(len(out["collisions"]), 1)
        self.assertFalse((self.local / up.relative_to(self.remote)).exists())
        self.assertFalse((self.remote / down.relative_to(self.local)).exists())

    def test_exclusions(self):
        threads = self.local / "projects" / "demo" / "threads"
        edir = self.th.path / "entries"
        (edir / "20261002T000000Z-imac-codex-log (Alice's conflicted copy 2026-10-02).md").write_text("x\n")
        (edir / ".partial-123-20261002T000001Z-imac-codex-log.md").write_text("x\n")
        (edir / "20261002T000002Z-imac-codex-log.md").write_bytes(b"")
        (threads / "_quarantine").mkdir()
        (threads / "_quarantine" / "old.md").write_text("q\n")
        (threads / "_legacy" / "history").mkdir(parents=True)
        (threads / "_legacy" / "history" / "plan.md").write_text("l\n")
        (self.local / "projects" / "demo" / "data").mkdir()
        (self.local / "projects" / "demo" / "data" / "big.bin").write_bytes(b"\0" * 1000)
        rc, out = self.sync()
        self.assertEqual(rc, 0)
        sent = set(tree(self.remote))
        self.assertEqual(len(sent), 4)
        self.assertTrue(all("conflicted" not in s and "_quarantine" not in s and "_legacy" not in s
                            and "/data/" not in s and "/." not in s for s in sent))
        self.assertTrue(any(r == "zero bytes" for _, r in out["skipped_local"]))

    def test_windows_invalid_name_not_uploaded(self):
        self.sync()
        th = self.rstore("hpc").new_thread("Bad names", "bad-names", "hpc", "claude-code")
        (th.path / "notes:1.txt").write_text("colon\n", encoding="utf-8")
        rc, out = self.sync()
        rel = (th.path / "notes:1.txt").relative_to(self.remote).as_posix()
        self.assertIn(rel, out["not_uploaded"])
        self.assertFalse((self.local / rel).exists())
        self.assertTrue((self.local / "projects" / "hpc" / "threads" / th.id / "thread.json").exists())

    def test_unknown_project_not_created_locally(self):
        self.sync()
        newp = self.remote / "projects" / "newproj" / "threads"
        newp.mkdir(parents=True)
        ts.Store(newp, "newproj", "test").new_thread("Orphan", "orphan", "hpc", "claude-code")
        rc, out = self.sync()
        self.assertEqual(rc, 3)
        self.assertTrue(out["errors"])
        self.assertFalse((self.local / "projects" / "newproj").exists())

    @unittest.skipUnless(sys.platform == "darwin", "Dropbox placeholder xattr is macOS-only here")
    def test_placeholder_never_read(self):
        e = self.th.write_entry("log", "- online-only on this host\n", "imac", "codex")
        subprocess.run(["xattr", "-w", "com.dropbox.placeholder", "1", str(e)], check=True)
        rc, out = self.sync()
        self.assertEqual(rc, 0)
        self.assertFalse((self.remote / e.relative_to(self.local)).exists())
        self.assertTrue(any("placeholder" in r for _, r in out["skipped_local"]))

    def test_concurrent_coordinators(self):
        self.sync()
        e = self.rthread().write_entry("log", "- raced\n", "hpc", "codex")
        with ThreadPoolExecutor(2) as ex:
            results = list(ex.map(lambda _: self.sync(), range(2)))
        self.assertEqual([rc for rc, _ in results], [0, 0])
        self.assertTrue((self.local / e.relative_to(self.remote)).exists())
        self.assertEqual(sum(len(o["conflicts"]) for _, o in results), 0)
        names = os.listdir(self.th.path / "entries")
        self.assertFalse([n for n in names if n.startswith(".")])

    def test_dry_run_changes_nothing(self):
        rc, out = self.sync("--dry-run")
        self.assertEqual((rc, out["result"], len(out["down"])), (0, "dry-run", 4))
        self.assertFalse(self.remote.exists())

    def test_transport_failure_is_fast_and_reported(self):
        rc, out = self.sync(remote="no-such-host.invalid")
        self.assertEqual((rc, out["result"]), (3, "transport-error"))


if __name__ == "__main__":
    unittest.main()
