#!/usr/bin/env python3
"""remote_sync.py — two-way union sync between the Dropbox thread store and a host without Dropbox (HPC).

Runs on a Mac coordinator (HPC has no Dropbox and no crontab). Both sides hold projects/<p>/threads/<id>/...
at identical relative paths: the Dropbox personal root here, ~/threads on HPC. Store files are immutable,
so a sync is a union:

  1. manifest both sides (relpath -> size, sha256) under projects/*/threads/ only, skipping dotfiles (in-flight
     .partial-*), "conflicted copy", _quarantine/, _legacy/, symlinks, zero-byte files and — locally — Dropbox
     placeholders, which are never read (no hydration);
  2. a relpath present on both sides with different bytes -> stop before transferring anything (exit 2);
  3. down: every local-only file; up: only remote-only files the remote host owns (entries named
     <utc>-<host>-..., and any file in a thread whose thread.json says created_host=<host>); any other
     remote-only file is reported, never copied;
  4. transfer as a tar stream over ssh; the receiver checks each sha256 and publishes every file with a temp
     dotfile + os.link, so it never overwrites and readers never see a partial file.

A re-run transfers nothing; two coordinators racing each other can only publish identical bytes. Nothing is
ever deleted or renamed on either side. ssh runs with BatchMode, so an expired ControlMaster fails fast
(exit 3) instead of waiting for Duo.

  remote_sync.py sync    [--remote hpc] [--remote-root ~/threads] [--root <store root>] [--dry-run] [--json]
  remote_sync.py status  (= sync --dry-run)
Exit: 0 ok · 2 collision/conflict (nothing overwritten) · 3 transport or remote error.
"""
from __future__ import annotations

import argparse
import base64
import io
import json
import os
import shlex
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import threadstore as ts  # noqa: E402

# Runs on both ends: inline on the remote via `python3 -c` (no installed copy, so no version skew; keep it
# Python 3.6-compatible for HPC's /usr/bin/python3) and exec'd locally.
HELPER_SRC = r'''
import hashlib, io, json, os, re, sys, tarfile

WIN_BAD = re.compile(r'[<>:"|?*\\\x00-\x1f]')
WIN_RESERVED = re.compile(r"^(con|prn|aux|nul|com[1-9]|lpt[1-9])(\..*)?$", re.I)
MAX_REL = 195          # leaves room for the longest host prefix (Windows, 41 chars) under the 240 limit
_LIBC = None


def ignored_part(part):
    return part.startswith(".") or part in ("_quarantine", "_legacy") or "conflicted copy" in part


def check_rel(rel):
    """Problem string, or "" if rel is a safe store path projects/<p>/threads/... for every host."""
    if "\\" in rel or rel.startswith("/") or len(rel) > MAX_REL:
        return "unsafe path or too long"
    parts = rel.split("/")
    if len(parts) < 4 or parts[0] != "projects" or parts[2] != "threads":
        return "outside projects/<p>/threads"
    for p in parts:
        if p in ("", ".", "..") or ignored_part(p):
            return "ignored or empty component"
        if WIN_BAD.search(p) or WIN_RESERVED.match(p) or p[-1] in " .":
            return "name not valid on Windows"
    return ""


def is_placeholder(path, st):
    if getattr(st, "st_flags", 0) & 0x40000000:          # SF_DATALESS
        return True
    if sys.platform == "darwin":
        global _LIBC
        if _LIBC is None:
            import ctypes
            _LIBC = (ctypes, ctypes.CDLL("/usr/lib/libSystem.B.dylib"))
        ctypes, lib = _LIBC
        n = lib.listxattr(os.fsencode(path), None, 0, 1)
        if n > 0:
            buf = ctypes.create_string_buffer(n)
            lib.listxattr(os.fsencode(path), buf, n, 1)
            return b"com.dropbox.placeholder" in buf.raw
    if os.name == "nt":
        return bool(getattr(st, "st_file_attributes", 0) & (0x1000 | 0x40000 | 0x400000))
    return False


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for c in iter(lambda: f.read(1 << 20), b""):
            h.update(c)
    return h.hexdigest()


def manifest(root, cache_path="", placeholders=False):
    files, owners, skipped = {}, {}, []
    cache, new_cache = {}, {}
    if cache_path:
        try:
            with open(cache_path) as f:
                cache = json.load(f)
        except (OSError, ValueError):
            cache = {}
    base = os.path.join(root, "projects")
    for dp, ds, fs in os.walk(base):
        rel_dir = os.path.relpath(dp, root).replace(os.sep, "/")
        dparts = rel_dir.split("/")
        keep = []
        for d in sorted(ds):
            if ignored_part(d) or os.path.islink(os.path.join(dp, d)):
                continue
            if len(dparts) == 2 and d != "threads":     # projects/<p>/<not threads>: data dirs etc., never synced
                continue
            keep.append(d)
        ds[:] = keep
        if len(dparts) < 3:
            continue
        for name in sorted(fs):
            rel = rel_dir + "/" + name
            path = os.path.join(dp, name)
            if ignored_part(name):
                continue
            st = os.lstat(path)
            if not os.path.isfile(path) or os.path.islink(path):
                skipped.append([rel, "not a regular file"])
                continue
            if placeholders and is_placeholder(path, st):
                skipped.append([rel, "online-only placeholder (not read)"])
                continue
            if st.st_size == 0:
                skipped.append([rel, "zero bytes"])
                continue
            key = [st.st_size, st.st_mtime_ns, st.st_ino]
            c = cache.get(rel)
            digest = c[3] if c and c[:3] == key else sha256_file(path)
            new_cache[rel] = key + [digest]
            files[rel] = [st.st_size, digest]
            parts = rel.split("/")
            if len(parts) == 5 and parts[4] == "thread.json":
                try:
                    with open(path, encoding="utf-8") as f:
                        owners["/".join(parts[:4])] = json.load(f).get("created_host") or ""
                except (OSError, ValueError):
                    skipped.append([rel, "unreadable thread.json"])
    if cache_path:
        try:
            os.makedirs(os.path.dirname(cache_path), exist_ok=True)
            tmp = cache_path + ".tmp-%d" % os.getpid()
            with open(tmp, "w") as f:
                json.dump(new_cache, f)
            os.replace(tmp, cache_path)
        except OSError:
            pass
    return {"files": files, "owners": owners, "skipped": skipped}


def publish_bytes(final, data, mtime):
    """'published', 'same' (identical file already there) or 'conflict' (different bytes; left untouched)."""
    d = os.path.dirname(final)
    os.makedirs(d, exist_ok=True)
    tmp = os.path.join(d, ".partial-sync-%d-%s" % (os.getpid(), os.path.basename(final)))
    try:
        with open(tmp, "xb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.utime(tmp, (mtime, mtime))
        try:
            os.link(tmp, final)
            return "published"
        except FileExistsError:
            pass
        except (AttributeError, NotImplementedError, OSError):
            if not os.path.lexists(final):
                os.rename(tmp, final)
                return "published"
        with open(final, "rb") as f:
            return "same" if f.read() == data else "conflict"
    finally:
        if os.path.lexists(tmp):
            os.unlink(tmp)


def receive(root, stream, expect, allow_new_projects):
    out = {"published": [], "same": [], "conflict": [], "error": []}
    tf = tarfile.open(fileobj=stream, mode="r|")
    for m in tf:
        rel = m.name
        prob = check_rel(rel) or ("" if m.isfile() else "not a regular file") or ("" if rel in expect else "unexpected")
        if not prob and not allow_new_projects and not os.path.isdir(os.path.join(root, *rel.split("/")[:3])):
            prob = "unknown project on the receiving side"
        if prob:
            out["error"].append([rel, prob])
            continue
        data = tf.extractfile(m).read()
        if hashlib.sha256(data).hexdigest() != expect[rel]:
            out["error"].append([rel, "sha256 mismatch in transit"])
            continue
        out[publish_bytes(os.path.join(root, *rel.split("/")), data, m.mtime)].append(rel)
    seen = set(out["published"]) | set(out["same"]) | set(out["conflict"]) | set(e[0] for e in out["error"])
    out["error"] += [[rel, "not received"] for rel in sorted(set(expect) - seen)]
    return out


def send(root, rels, out):
    tf = tarfile.open(fileobj=out, mode="w|", format=tarfile.PAX_FORMAT)
    for rel in rels:
        if check_rel(rel):
            continue
        path = os.path.join(root, *rel.split("/"))
        with open(path, "rb") as f:
            data = f.read()
        ti = tarfile.TarInfo(rel)
        ti.size, ti.mtime, ti.mode = len(data), int(os.stat(path).st_mtime), 0o644
        tf.addfile(ti, io.BytesIO(data))
    tf.close()


if __name__ == "__main__":
    op, root = sys.argv[1], os.path.expanduser(sys.argv[2])
    cache = os.path.expanduser(sys.argv[3]) if len(sys.argv) > 3 else ""
    if op == "manifest":
        res = manifest(root, cache) if os.path.isdir(root) else {"files": {}, "owners": {}, "skipped": [], "missing_root": True}
        sys.stdout.write(json.dumps(res))
    elif op == "receive":
        head = json.loads(sys.stdin.buffer.readline().decode("utf-8"))
        os.makedirs(root, exist_ok=True)
        sys.stdout.write(json.dumps(receive(root, sys.stdin.buffer, head["expect"], True)))
    elif op == "send":
        send(root, json.loads(sys.stdin.buffer.readline().decode("utf-8")), sys.stdout.buffer)
    else:
        sys.exit("unknown op " + op)
'''

H: dict = {"__name__": "hpc_sync_helper"}
exec(compile(HELPER_SRC, "hpc_sync_helper", "exec"), H)
BOOT = "import base64;exec(compile(base64.b64decode('%s'),'hpc_sync_helper','exec'))" % \
    base64.b64encode(HELPER_SRC.encode()).decode()
REMOTE_CACHE = "~/.cache/thread-sync/manifest-mirror.json"
CHUNK = 16 << 20


class Remote:
    def __init__(self, a):
        self.a = a

    def run(self, op: str, stdin: bytes = b"") -> bytes:
        a = self.a
        if a.remote == "local":           # tests: the helper against a second local root
            cmd = [sys.executable, "-c", BOOT, op, a.remote_root, a.remote_cache]
        else:
            rc = " ".join(shlex.quote(x) for x in (a.remote_python, "-c", BOOT, op, a.remote_root, a.remote_cache))
            cmd = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=20", "-o", "ServerAliveInterval=15",
                   "-o", "ServerAliveCountMax=4", a.remote, rc]
        try:
            p = subprocess.run(cmd, input=stdin, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=a.timeout)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise SystemExit(self.fail(f"{op}: {exc}"))
        if p.returncode:
            raise SystemExit(self.fail(f"{op}: exit {p.returncode}: {p.stderr.decode(errors='replace').strip()[-600:]}"))
        return p.stdout

    def fail(self, msg: str) -> int:
        report(self.a, {"result": "transport-error", "error": msg})
        return 3


def owned(rel: str, tag: str, owners: dict) -> bool:
    parts = rel.split("/")
    if len(parts) == 6 and parts[4] in ("entries", "requests", "automated", "labels"):
        m = {"entries": ts.ENTRY_RE, "requests": ts.REQUEST_RE, "automated": ts.AUTO_RE, "labels": ts.LABEL_RE}[parts[4]].match(parts[5])
        return bool(m) and m["host"] == tag
    return len(parts) >= 5 and owners.get("/".join(parts[:4])) == tag


def tar_of(root: Path, rels: list) -> bytes:
    buf = io.BytesIO()
    H["send"](str(root), rels, buf)
    return buf.getvalue()


def chunks(rels: list, files: dict):
    cur, size = [], 0
    for r in rels:
        if cur and size + files[r][0] > CHUNK:
            yield cur
            cur, size = [], 0
        cur.append(r)
        size += files[r][0]
    if cur:
        yield cur


def default_log() -> Path:
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Logs" / "thread-sync-hpc.log"
    return Path.home() / ".cache" / "thread-sync" / "sync.log"


def report(a, summary: dict) -> None:
    summary = {"utc": ts.utc_now(), "remote": a.remote, "root": str(a.root), "dry_run": a.dry_run, **summary}
    try:
        log = Path(a.log).expanduser()
        log.parent.mkdir(parents=True, exist_ok=True)
        with log.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(summary, sort_keys=True) + "\n")
    except OSError:
        pass
    if a.json:
        print(json.dumps(summary, indent=1, sort_keys=True))
        return
    print(f"[{summary['utc']}] {summary.get('result')}  remote={a.remote}:{a.remote_root}")
    for k in ("down", "up", "down_published", "down_same", "up_published", "up_same"):
        if k in summary:
            print(f"  {k:15} {summary[k] if isinstance(summary[k], int) else len(summary[k])}")
    for k in ("collisions", "conflicts", "errors", "not_uploaded", "skipped_local", "skipped_remote"):
        for item in summary.get(k, [])[:20]:
            print(f"  {k}: {item}")
    if summary.get("error"):
        print(f"  error: {summary['error']}")


def cmd_sync(a) -> int:
    root = a.root
    if not (root / "projects").is_dir():
        raise SystemExit(f"hpc_sync: {root}/projects does not exist")
    local = H["manifest"](str(root), str(Path(a.local_cache).expanduser()), True)
    remote = json.loads(Remote(a).run("manifest").decode("utf-8"))
    lf, rf = local["files"], remote["files"]
    owners = {**local["owners"], **remote["owners"]}
    collisions = [[r, lf[r][1], rf[r][1]] for r in sorted(set(lf) & set(rf)) if lf[r][1] != rf[r][1]]
    down = sorted(set(lf) - set(rf))
    up_cand = sorted(set(rf) - set(lf))
    up = [r for r in up_cand if owned(r, a.remote_host, owners) and not H["check_rel"](r)]
    not_uploaded = [r for r in up_cand if r not in up]
    base = {"local_files": len(lf), "remote_files": len(rf), "not_uploaded": not_uploaded,
            "skipped_local": local["skipped"], "skipped_remote": remote["skipped"]}
    if collisions:
        report(a, {**base, "result": "collision", "collisions": collisions, "down": len(down), "up": len(up)})
        return 2
    if a.dry_run:
        report(a, {**base, "result": "dry-run", "down": down, "up": up})
        return 0
    res = {"down_published": [], "down_same": [], "up_published": [], "up_same": [], "conflicts": [], "errors": []}
    for batch in chunks(down, lf):
        head = json.dumps({"expect": {r: lf[r][1] for r in batch}}).encode() + b"\n"
        out = json.loads(Remote(a).run("receive", head + tar_of(root, batch)).decode("utf-8"))
        res["down_published"] += out["published"]
        res["down_same"] += out["same"]
        res["conflicts"] += [["remote", r] for r in out["conflict"]]
        res["errors"] += [["remote"] + e for e in out["error"]]
    for batch in chunks(up, rf):
        data = Remote(a).run("send", json.dumps(batch).encode() + b"\n")
        out = H["receive"](str(root), io.BytesIO(data), {r: rf[r][1] for r in batch}, False)
        res["up_published"] += out["published"]
        res["up_same"] += out["same"]
        res["conflicts"] += [["local", r] for r in out["conflict"]]
        res["errors"] += [["local"] + e for e in out["error"]]
    result = "conflict" if res["conflicts"] else ("error" if res["errors"] else "ok")
    report(a, {**base, **res, "result": result})
    return 2 if res["conflicts"] else (3 if res["errors"] else 0)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", choices=["sync", "status"])
    ap.add_argument("--remote", default="hpc", help="ssh alias of the Dropbox-less host ('local' = test transport)")
    ap.add_argument("--remote-root", default="~/threads", help="store root on the remote (holds projects/)")
    ap.add_argument("--remote-host", default="hpc", help="the remote's HOST_TAG (decides what may come up)")
    ap.add_argument("--remote-python", default="python3")
    ap.add_argument("--remote-cache", default=REMOTE_CACHE)
    ap.add_argument("--root", help="local store root (default: threadstore.store_root(), i.e. Dropbox)")
    ap.add_argument("--local-cache", default="~/.cache/thread-sync/manifest-local.json")
    ap.add_argument("--log", default=str(default_log()))
    ap.add_argument("--timeout", type=float, default=600)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    a.dry_run = a.dry_run or a.command == "status"
    a.root = Path(a.root).expanduser().resolve() if a.root else ts.store_root()
    if a.root is None:
        raise SystemExit("hpc_sync: no local store root (Dropbox not found; pass --root)")
    t0 = time.time()
    rc = cmd_sync(a)
    if not a.json:
        print(f"  took {time.time() - t0:.1f}s, exit {rc}")
    return rc


if __name__ == "__main__":
    sys.exit(main())
