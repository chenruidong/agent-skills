"""threadstore.py — thread store v2 (shared by thread.py, thread_hook.py, daily_log.py and the dashboard).

Store:  $DROPBOX_ROOT/projects/<project>/threads/<thread-id>/
          thread.json                                   written once (immutable)
          entries/<YYYYMMDDTHHMMSSZ>-<host>-<agent>-<kind>[-N].md   written once, never rewritten
          plan.legacy.md, progress.legacy.md            frozen v1 files of converted threads
Invariants: a file is written once, by the host named in it; publication is atomic and never overwrites;
readers order by filename (not mtime) and skip dotfiles, "conflicted copy", _quarantine/ and zero-byte files;
no index/manifest/lock/db files in the store (caches live outside Dropbox).
"""
from __future__ import annotations

import datetime as _dt
import json
import os
import platform
import re
import subprocess
import sys
from pathlib import Path

FORMAT = 2
ENTRY_RE = re.compile(r"^(?P<utc>\d{8}T\d{6}Z)-(?P<host>[a-z0-9]+)-(?P<agent>[a-z0-9-]+?)-(?P<kind>log|plan|status|handoff)"
                      r"(?:-(?P<n>\d+))?\.md$")
KINDS = ("log", "plan", "status", "handoff")
STATUSES = ("active", "parked", "done")
MAX_PATH = 240
SCRATCH_PROJECT = "scratch"      # catch-all store for folders that name no project (not a clone, not under projects/<p>/)
WIN_BAD = re.compile(r'[<>:"|?*\x00-\x1f]')
WIN_RESERVED = re.compile(r"^(con|prn|aux|nul|com[1-9]|lpt[1-9])(\..*)?$", re.I)
KNOWN_MACHINES = {  # informational host attribution for legacy records (never used to pick the writer's tag)
    "workstation-1": "workstation", "laptop-1": "laptop", "hpc": "hpc",
}
STAMP_RE = re.compile(
    r"^###\s+(?P<date>\d{4}-\d{2}-\d{2})\s+(?P<time>\d{1,2}:\d{2})"
    r"(?:\s+(?P<tz>[A-Za-z]{2,5}|[+-]\d{2}:?\d{2}))?"
    r"\s*·\s*(?P<agent>[^·]+?)\s*·\s*(?P<machine>[^·]+?)(?:\s*·\s*(?P<extra>.*?))?\s*$")


class StoreError(RuntimeError):
    """The thread store cannot be used safely; writers must stop and tell the user."""


# ---------------------------------------------------------------- environment
def _git(*args: str, cwd: Path | None = None, timeout: float = 2.0) -> str | None:
    try:
        out = subprocess.run(["git", *args], cwd=str(cwd) if cwd else None, capture_output=True, text=True,
                             timeout=timeout, env=dict(os.environ, GIT_OPTIONAL_LOCKS="0"))
    except (OSError, subprocess.TimeoutExpired):
        return None
    return out.stdout.strip() if out.returncode == 0 else None


def machine_name() -> str:
    if os.environ.get("THREAD_HANDOFF_MACHINE"):
        return os.environ["THREAD_HANDOFF_MACHINE"]
    node = re.sub(r"\.(local|lan|home|localdomain)$", "", platform.node() or "unknown")
    return node.split(".")[0] or "unknown"


def host_tag(required: bool = True) -> str | None:
    """Explicit per-machine tag (HOST_TAG env or ~/.config/thread-handoff/host). Never inferred from names."""
    tag = os.environ.get("THREAD_HOST_TAG") or os.environ.get("HOST_TAG")
    for f in (Path.home() / ".config" / "thread-handoff" / "host", Path.home() / ".agents" / "thread-handoff" / "host"):
        if tag:
            break
        try:                       # second location: hosts whose ~/.config is not writable (Mac Studio)
            tag = f.read_text(encoding="utf-8").strip()
        except OSError:
            tag = ""
    if tag and not re.fullmatch(r"[a-z0-9]{2,16}", tag):
        raise StoreError(f"invalid host tag {tag!r} (want lowercase letters/digits)")
    if not tag and required:
        raise StoreError("no host tag: set HOST_TAG or write it to ~/.config/thread-handoff/host (or ~/.agents/thread-handoff/host) "
                         "(macmini | imac | macstudio | winrig | hpc)")
    return tag or None


def detect_agent() -> str:
    if os.environ.get("THREAD_HANDOFF_AGENT"):
        return os.environ["THREAD_HANDOFF_AGENT"]
    env = os.environ
    if env.get("CLAUDECODE") or env.get("CLAUDE_CODE_ENTRYPOINT") or env.get("CLAUDE_PROJECT_DIR"):
        return "claude-code"
    if any(k.startswith("CODEX_") for k in env):
        return "codex"
    if env.get("ANTIGRAVITY_AGENT") or env.get("ANTIGRAVITY_CONVERSATION_ID"):
        return "antigravity"
    return "agent"


def dropbox_root() -> Path | None:
    """The personal project root: DROPBOX_ROOT, else the business path in Dropbox's info.json."""
    env = os.environ.get("DROPBOX_ROOT")
    if env:
        return Path(env).expanduser().resolve()
    cands = [Path.home() / ".dropbox" / "info.json"]
    if os.environ.get("LOCALAPPDATA"):
        cands.append(Path(os.environ["LOCALAPPDATA"]) / "Dropbox" / "info.json")
    if os.environ.get("APPDATA"):
        cands.append(Path(os.environ["APPDATA"]) / "Dropbox" / "info.json")
    for c in cands:
        try:
            info = json.loads(c.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        acct = info.get("business") or info.get("personal") or {}
        if acct.get("path"):
            return Path(acct["path"]).resolve()
    return None


def _config_value(name: str) -> str:
    for d in (Path.home() / ".config" / "thread-handoff", Path.home() / ".agents" / "thread-handoff"):
        try:
            v = (d / name).read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if v:
            return v
    return ""


def store_root() -> Path | None:
    """The directory holding projects/<p>/threads: THREAD_STORE_ROOT, else ~/.config/thread-handoff/store-root,
    else the Dropbox personal root. A host without Dropbox (HPC) points it at its synced mirror (~/threads)."""
    v = os.environ.get("THREAD_STORE_ROOT") or _config_value("store-root")
    if v:
        return Path(v).expanduser().resolve()
    return dropbox_root()


def default_project() -> str | None:
    """Last-resort project when nothing else resolves (THREAD_DEFAULT_PROJECT or ~/.config/thread-handoff/default-project).
    Set only on hosts whose work is mostly outside repos (HPC: `hpc`); unset on the Macs."""
    name = os.environ.get("THREAD_DEFAULT_PROJECT") or _config_value("default-project")
    if name and not re.fullmatch(r"[A-Za-z0-9._-]+", name):
        raise StoreError(f"bad default project {name!r}")
    return name or None


def project_from_path(cwd: Path, root: Path | None) -> str | None:
    """`<root>/projects/<p>/…` names its own project (data folders, notes, a clone's symlinked `output/`).
    `cwd` is already resolved, so a link into Dropbox lands here. None when <p> has no threads store."""
    if root is None:
        return None
    projects = (root / "projects").resolve()
    try:
        parts = cwd.relative_to(projects).parts
    except ValueError:
        return None
    if parts and re.fullmatch(r"[A-Za-z0-9._-]+", parts[0]) and (projects / parts[0] / "threads").is_dir():
        return parts[0]
    return None


def known_projects(root: Path | None) -> list[str]:
    if root is None:
        return []
    try:
        return sorted(p.parent.name for p in (root / "projects").glob("*/threads") if p.is_dir())
    except OSError:
        return []


def main_worktree_root(start: Path) -> Path | None:
    start = start.resolve()
    if not _git("rev-parse", "--show-toplevel", cwd=start):
        return None
    common = _git("rev-parse", "--path-format=absolute", "--git-common-dir", cwd=start) \
        or _git("rev-parse", "--git-common-dir", cwd=start)
    if common:
        g = Path(common)
        g = (start / g if not g.is_absolute() else g).resolve()
        if g.name == ".git":
            return g.parent
    top = _git("rev-parse", "--show-toplevel", cwd=start)
    return Path(top).resolve() if top else None


def _icloud_xattr(folder: Path, name: str) -> bytes | None:
    """Some macOS Python builds omit os.getxattr; use the system reader in that case."""
    getter = getattr(os, "getxattr", None)
    try:
        if getter is not None:
            return getter(folder, name)
        result = subprocess.run(["/usr/bin/xattr", "-p", name, str(folder)], capture_output=True, timeout=1)
        return result.stdout if result.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired):
        return None


def icloud_scope(start: Path) -> Path | None:
    """Personal iCloud paths; Desktop/Documents require actual macOS iCloud metadata.

    Resolve aliases before containment checks; classify outside worktrees by their main repo.
    Merely naming a folder 'icloud' or 'Documents' never makes it personal.
    """
    start = start.resolve()
    home = Path.home()
    cloud = (home / "Library" / "Mobile Documents" / "com~apple~CloudDocs").resolve()
    if start == cloud or cloud in start.parents:
        return cloud
    if sys.platform == "darwin":
        for name in ("Documents", "Desktop"):
            folder = (home / name).resolve()
            if start != folder and folder not in start.parents:
                continue
            domain = _icloud_xattr(folder, "com.apple.file-provider-domain-id") or b""
            if (domain.startswith(b"com.apple.CloudDocs.iCloudDriveFileProvider/") or
                    _icloud_xattr(folder, "com.apple.icloud.desktop") is not None):
                return folder
    return None


def icloud_store(cwd: Path, repo: Path | None) -> "Store | None":
    """Resolve personal threads before any work store/env/marker fallback; never create on a read."""
    base = repo or cwd
    scope = icloud_scope(base)
    if scope is None:
        return None
    if repo is None:
        for folder in (cwd, *cwd.parents):
            if folder != scope and scope not in folder.parents:
                break
            if (folder / ".threads").exists() or is_link(folder / ".threads"):
                base = folder
                break
    path = base / ".threads"
    if is_link(path):
        raise StoreError(f"{path} is a link; iCloud projects require a repo-local .threads directory. "
                         "Preserve existing records and repair this link; never fall back to Dropbox.")
    if path.exists() and not path.is_dir():
        raise StoreError(f"{path} is not a directory")
    return Store(path, base.name, "icloud-local", local_only=True)


def is_link(p: Path) -> bool:
    """Symlink, or a Windows junction."""
    if p.is_symlink():
        return True
    isj = getattr(os.path, "isjunction", None)
    if isj and isj(str(p)):
        return True
    if os.name == "nt":
        try:
            return bool(os.lstat(p).st_file_attributes & 0x400)   # FILE_ATTRIBUTE_REPARSE_POINT
        except OSError:
            return False
    return False


def make_link(target: Path, link: Path) -> None:
    if os.name == "nt":
        import _winapi
        _winapi.CreateJunction(str(target), str(link))
    else:
        os.symlink(str(target), str(link))


# ---------------------------------------------------------------- store resolution
class Store:
    def __init__(self, path: Path, project: str, via: str, local_only: bool = False):
        self.path, self.project, self.via, self.local_only = path, project, via, local_only

    def __repr__(self):
        return f"Store({self.project!r}, {str(self.path)!r}, via={self.via})"

    # -- threads
    def thread_dirs(self) -> list[Path]:
        try:
            return sorted(p for p in self.path.iterdir() if p.is_dir() and not p.name.startswith((".", "_"))
                          and "conflicted copy" not in p.name)
        except OSError:
            return []

    def threads(self) -> list["Thread"]:
        return [Thread(d) for d in self.thread_dirs()]

    def find(self, ref: str) -> "Thread":
        cand = Path(ref).expanduser()
        if cand.is_dir() and cand.resolve().parent == self.path.resolve():
            return Thread(cand.resolve())
        exact = self.path / ref
        if exact.is_dir():
            return Thread(exact)
        hits = [d for d in self.thread_dirs() if ref in d.name]
        if len(hits) == 1:
            return Thread(hits[0])
        if hits:
            raise StoreError(f"ambiguous thread {ref!r}: " + ", ".join(h.name for h in hits))
        raise StoreError(f"no thread matching {ref!r} in {self.path}")

    def new_thread(self, title: str, slug: str, host: str, agent: str) -> "Thread":
        check_name(slug)
        self.prepare_write()
        base = f"{_dt.date.today().isoformat()}-{host}-{slug}"
        name, n = base, 2
        while True:
            d = self.path / name
            check_path(d / "entries" / ("20260101T000000Z-" + host + "-" + agent + "-plan-99.md"))
            try:
                d.mkdir(parents=False)
                break
            except FileExistsError:
                name, n = f"{base}-{n}", n + 1
        (d / "entries").mkdir()
        meta = {"format": FORMAT, "id": name, "title": title, "created_utc": utc_now(),
                "created_host": host, "created_agent": agent, "created_machine": machine_name()}
        publish(d / "thread.json", json.dumps(meta, indent=2, ensure_ascii=False) + "\n")
        return Thread(d)

    def prepare_write(self) -> None:
        """Only an explicit writer initializes an iCloud store or its daily-log exclusion marker."""
        if self.via != "icloud-local":
            return
        if is_link(self.path):
            raise StoreError(f"{self.path} became a link; refusing a personal thread write")
        self.path.mkdir(exist_ok=True)
        marker = self.path / ".local-only"
        if is_link(marker) or (marker.exists() and not marker.is_file()):
            raise StoreError(f"{marker} must be a regular file")
        if not marker.exists():
            try:
                publish(marker, "Personal iCloud project: repo-local threads; exclude from work daily log.\n")
            except FileExistsError:
                pass


def store_from_link(link: Path, root: Path | None, host: str | None) -> Store:
    """Validate a `.threads` link: must resolve, must not be a real directory, must sit in projects/<p>/threads."""
    if not is_link(link):
        if (link / ".local-only").exists():
            return Store(link.resolve(), link.parent.name, "local-only", local_only=True)
        raise StoreError(f"{link} is a real directory, not a link to the shared store. "
                         "This is a legacy (v1) store or a stray copy: do not write here; tell the user.")
    try:
        target = link.resolve(strict=True)
    except (OSError, RuntimeError):
        raise StoreError(f"{link} points to a missing target ({os.readlink(link) if link.is_symlink() else 'junction'}); "
                         "is the Dropbox volume mounted and synced?")
    if not target.is_dir():
        raise StoreError(f"{link} -> {target} is not a directory")
    if root is None:
        raise StoreError("cannot find the store root (Dropbox root, or THREAD_STORE_ROOT / "
                         "~/.config/thread-handoff/store-root on a host without Dropbox); refusing to guess")
    projects = (root / "projects").resolve()
    if target.name != "threads" or target.parent.parent != projects:
        raise StoreError(f"{link} -> {target} is not {root}/projects/<project>/threads")
    return Store(target, target.parent.name, "link")


def resolve_store(cwd: Path | None = None, host: str | None = None) -> Store | None:
    """None = this directory has no thread store (stay quiet). StoreError = unsafe, refuse to write."""
    cwd = (cwd or Path.cwd()).resolve()
    repo = main_worktree_root(cwd)
    personal = icloud_store(cwd, repo)
    if personal is not None:
        return personal
    root = store_root()
    if os.environ.get("THREAD_PROJECT"):
        if root is None:
            raise StoreError("THREAD_PROJECT is set but the store root is unknown")
        p = root / "projects" / os.environ["THREAD_PROJECT"] / "threads"
        if not p.is_dir():
            raise StoreError(f"project store {p} does not exist")
        return Store(p.resolve(), os.environ["THREAD_PROJECT"], "env")
    if repo is not None:
        link = repo / ".threads"
        if link.exists() or is_link(link):
            return store_from_link(link, root, host)
    for d in (cwd, *cwd.parents):
        marker = d / ".threads-project"
        if marker.is_file():
            name = marker.read_text(encoding="utf-8").strip()
            if root is None or not re.fullmatch(r"[A-Za-z0-9._-]+", name):
                raise StoreError(f"bad marker {marker} (project {name!r}, store root {root})")
            p = root / "projects" / name / "threads"
            if not p.is_dir():
                raise StoreError(f"{marker} names project {name!r} but {p} does not exist (Dropbox not synced?)")
            return Store(p.resolve(), name, "marker")
        if (d / ".threads").is_dir() and not is_link(d / ".threads") and repo is None:
            raise StoreError(f"{d / '.threads'} is a legacy v1 store in a non-repo folder; it was migrated to "
                             "projects/<project>/threads — add/repair the .threads-project marker; do not write here.")
    name = project_from_path(cwd, root)
    if name:
        return Store((root / "projects" / name / "threads").resolve(), name, "path")
    dp = default_project()
    if dp:
        if root is None:
            raise StoreError(f"default project {dp!r} is set but the store root is unknown")
        p = root / "projects" / dp / "threads"
        if not p.is_dir():
            raise StoreError(f"default project store {p} does not exist (mirror not synced yet?)")
        return Store(p.resolve(), dp, "default")
    if root is not None:                # unbound folder: log to the catch-all rather than nowhere (quiet until it syncs)
        p = root / "projects" / SCRATCH_PROJECT / "threads"
        if p.is_dir():
            return Store(p.resolve(), SCRATCH_PROJECT, "fallback")
    return None


# ---------------------------------------------------------------- names, paths, time
def utc_now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def local_now() -> str:
    return _dt.datetime.now().astimezone().strftime("%Y-%m-%d %H:%M %Z")


def check_name(name: str) -> None:
    if not name or WIN_BAD.search(name) or name.rstrip(". ") != name or WIN_RESERVED.match(name) or len(name) > 60:
        raise StoreError(f"unsafe name {name!r} (Windows-illegal, reserved, trailing dot/space, or too long)")


def check_path(p: Path) -> None:
    """Windows-safe last components and a total length budget valid on every host."""
    for part in (p.name, p.parent.name):
        if WIN_BAD.search(part) or part.rstrip(". ") != part or WIN_RESERVED.match(part):
            raise StoreError(f"unsafe path component {part!r}")
    if len(str(p)) > MAX_PATH:
        raise StoreError(f"path too long ({len(str(p))} > {MAX_PATH}): {p}")


# ---------------------------------------------------------------- atomic publish (no overwrite)
def publish(final: Path, text: str) -> Path:
    """Write `final` atomically and never overwrite an existing file (FileExistsError instead)."""
    check_path(final)
    partial = final.with_name(f".partial-{os.getpid()}-{final.name}")
    with open(partial, "x", encoding="utf-8", newline="\n") as fh:
        fh.write(text)
        fh.flush()
        os.fsync(fh.fileno())
    try:
        try:
            os.link(partial, final)                 # atomic, fails if final exists
        except FileExistsError:
            raise
        except (AttributeError, NotImplementedError, OSError):
            if os.path.lexists(final):              # no hard links here: names embed the host, so only
                raise FileExistsError(str(final))   # this host can race itself; Windows rename never replaces
            os.rename(partial, final)
    finally:
        if os.path.lexists(partial):
            os.unlink(partial)
    return final


# ---------------------------------------------------------------- legacy (v1) parsers, identical to daily_log v1
LIST_ITEM_RE = re.compile(r"^[-*+]\s+(?P<body>.*)$")
ENTRY_METADATA_RE = re.compile(r"^(?:Updated|Repo state):\s", re.I)
DECISION_RE = re.compile(r"^-\s+(?P<date>\d{4}-\d{2}-\d{2})\s*·\s*(?P<text>.+)$")
LOOSE_STAMP_RE = re.compile(
    r"^###\s+(?P<date>\d{4}-\d{2}-\d{2})(?P<label>.*?)"
    r"\s*·\s*(?P<agent>[^·]+?)\s*·\s*(?P<machine>[^·]+?)(?:\s*·\s*(?P<extra>.*?))?\s*$")


def parse_progress_text(text: str, title: str = "") -> dict:
    out = {"title": title, "current": {}, "entries": []}
    in_log, cur, current_key, paragraph_break = False, None, None, True
    for line in text.splitlines():
        if line.startswith("# "):
            out["title"] = re.sub(r"^Progress\s*[—-]\s*", "", line[2:].strip())
            continue
        if line.startswith("## Log"):
            in_log, current_key = True, None
            continue
        if not in_log:
            m = re.match(r"^-\s*([A-Za-z][A-Za-z0-9 /_-]*?(?:,\s*in order)?):\s*(.*)$", line)
            if m:
                current_key = m.group(1).strip().lower()
                if current_key.startswith("next action"):
                    current_key = "next action"
                out["current"][current_key] = m.group(2).strip()
            elif current_key:
                s = line.strip()
                if s and not s.startswith(("<!--", "## ")):
                    out["current"][current_key] = (out["current"][current_key] + " " + s).strip()
            continue
        m = STAMP_RE.match(line)
        if m:
            cur = {"date": m["date"], "time": m["time"].zfill(5), "tz": m["tz"] or "", "agent": m["agent"].strip(),
                   "machine": m["machine"].strip(), "extra": (m["extra"] or "").strip(), "bullets": []}
            out["entries"].append(cur)
            paragraph_break = True
            continue
        if line.startswith("### "):
            loose = LOOSE_STAMP_RE.match(line)
            if loose:
                label = loose["label"].strip()
                cur = {"date": loose["date"], "time": "", "tz": "", "agent": loose["agent"].strip(),
                       "machine": loose["machine"].strip(),
                       "extra": " · ".join(x for x in (label, (loose["extra"] or "").strip()) if x), "bullets": []}
            else:
                cur = {"date": "", "time": "", "tz": "", "agent": "?", "machine": "?", "extra": line[4:].strip(), "bullets": []}
            out["entries"].append(cur)
            paragraph_break = True
            continue
        if cur is not None:
            s = line.strip()
            if not s:
                paragraph_break = True
                continue
            if s.startswith("<!--"):
                continue
            item = LIST_ITEM_RE.match(s)
            if item:
                body = item["body"].strip()
                if body and not ENTRY_METADATA_RE.match(body):
                    cur["bullets"].append(body)
                    paragraph_break = False
                continue
            if s.startswith("```"):
                paragraph_break = True
                continue
            if paragraph_break or not cur["bullets"]:
                cur["bullets"].append(s)
            else:
                cur["bullets"][-1] += " " + s
            paragraph_break = False
    return out


def parse_plan_text(text: str, title: str = "") -> dict:
    out = {"title": title, "status": "?", "steps_done": 0, "steps_total": 0, "decisions": [], "goal": ""}
    section = ""
    for line in text.splitlines():
        if line.startswith("# "):
            out["title"] = line[2:].strip()
            continue
        if line.startswith("## "):
            section = line[3:].strip().lower()
            continue
        if line.startswith("|"):
            cells = [c.strip() for c in line.strip("|").split("|")]
            if len(cells) >= 2 and cells[0] == "Status":
                out["status"] = cells[1]
            continue
        if section == "steps":
            if re.match(r"^\s*-\s*\[[xX]\]", line):
                out["steps_done"] += 1
                out["steps_total"] += 1
            elif re.match(r"^\s*-\s*\[\s\]", line):
                out["steps_total"] += 1
        elif section == "decisions":
            m = DECISION_RE.match(line.strip())
            if m and not m["text"].startswith("thread started"):
                out["decisions"].append({"date": m["date"], "text": m["text"].strip()})
        elif section == "goal":
            s = line.strip()
            if s and not s.startswith("<!--") and not out["goal"]:
                out["goal"] = s
    return out


# ---------------------------------------------------------------- threads and entries
def split_front_matter(text: str) -> tuple[dict, str]:
    meta = {}
    if text.startswith("---\n"):
        end = text.find("\n---\n", 4)
        if end != -1:
            for line in text[4:end].splitlines():
                k, sep, v = line.partition(":")
                if sep:
                    meta[k.strip()] = v.strip()
            return meta, text[end + 5:]
    return meta, text


class Thread:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.id = self.path.name

    def meta(self) -> dict:
        try:
            return json.loads((self.path / "thread.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {"id": self.id, "title": self.id}

    def entry_files(self) -> tuple[list[tuple[re.Match, Path]], list[str]]:
        """Valid entries sorted by filename, plus a list of skipped names (with reasons)."""
        good, skipped = [], []
        edir = self.path / "entries"
        try:
            names = sorted(os.listdir(edir))
        except OSError:
            return [], []
        for n in names:
            p = edir / n
            if n.startswith("."):
                continue
            if "conflicted copy" in n:
                skipped.append(f"{n}: conflicted copy")
                continue
            m = ENTRY_RE.match(n)
            if not m:
                skipped.append(f"{n}: unrecognised name")
                continue
            try:
                if p.stat().st_size == 0:
                    skipped.append(f"{n}: zero bytes (still syncing?)")
                    continue
            except OSError:
                continue
            good.append((m, p))
        good.sort(key=lambda mp: (mp[0]["utc"], mp[1].name))
        return good, skipped

    def write_entry(self, kind: str, body: str, host: str, agent: str, extra_meta: dict | None = None) -> Path:
        if kind not in KINDS:
            raise StoreError(f"unknown entry kind {kind}")
        agent = re.sub(r"[^a-z0-9-]+", "-", agent.lower()).strip("-") or "agent"
        utc = utc_now()
        meta = {"thread": self.id, "kind": kind, "utc": utc, "local": local_now(), "host": host, "agent": agent,
                "machine": machine_name()}
        meta.update(extra_meta or {})
        text = "---\n" + "".join(f"{k}: {v}\n" for k, v in meta.items()) + "---\n" + body.rstrip("\n") + "\n"
        edir = self.path / "entries"
        edir.mkdir(exist_ok=True)
        for n in range(1, 100):
            name = f"{utc}-{host}-{agent}-{kind}" + (f"-{n}" if n > 1 else "") + ".md"
            try:
                return publish(edir / name, text)
            except FileExistsError:
                continue
        raise StoreError("could not find a free entry name")

    def view(self) -> dict:
        """Merged read model: same keys daily_log v1 produced per thread, plus paths."""
        meta = self.meta()
        legacy_plan, legacy_prog = self.path / "plan.legacy.md", self.path / "progress.legacy.md"
        # Local v1 histories remain frozen at their original paths; append v2 entries beside them.
        if not legacy_plan.exists():
            legacy_plan = self.path / "plan.md"
        if not legacy_prog.exists():
            legacy_prog = self.path / "progress.md"
        title = meta.get("title") or self.id
        plan_text = legacy_plan.read_text(encoding="utf-8", errors="replace") if legacy_plan.exists() else ""
        prog = parse_progress_text(legacy_prog.read_text(encoding="utf-8", errors="replace"), title) \
            if legacy_prog.exists() else {"title": title, "current": {}, "entries": []}
        status_override, last_utc = None, None
        entries, skipped = self.entry_files()
        for m, p in entries:
            try:
                fm, body = split_front_matter(p.read_text(encoding="utf-8", errors="replace"))
            except OSError:
                continue
            last_utc = m["utc"]
            if m["kind"] == "plan":
                plan_text = body
                continue
            if m["kind"] == "status":
                status_override = fm.get("status") or status_override
            log_part, _, cur_part = ("\n" + body).partition("\n## Current state")
            pe = parse_progress_text("## Log\n" + log_part, title)["entries"]
            for e in pe:
                e["kind"] = m["kind"]
                e["file"] = p.name
            prog["entries"].extend(pe)
            if cur_part.strip():
                prog["current"] = parse_progress_text(cur_part, title)["current"]
        plan = parse_plan_text(plan_text, title) if plan_text else {
            "title": title, "status": "?", "steps_done": 0, "steps_total": 0, "decisions": [], "goal": ""}
        if status_override:
            plan["status"] = status_override
        return {"id": self.id, "path": str(self.path), "title": plan["title"] or title, "status": plan["status"],
                "goal": plan["goal"], "steps_done": plan["steps_done"], "steps_total": plan["steps_total"],
                "decisions": plan["decisions"], "current": prog["current"], "entries": prog["entries"],
                "plan_text": plan_text, "last_entry_utc": last_utc, "skipped": skipped,
                "created_host": meta.get("created_host"), "format": meta.get("format", 1)}

    def latest_entry_utc_for(self, host: str) -> str | None:
        good, _ = self.entry_files()
        times = [m["utc"] for m, _ in good if m["host"] == host]
        return max(times) if times else None


def stamp_line(agent: str, repo_cwd: Path | None = None) -> tuple[str, dict]:
    cwd = repo_cwd or Path.cwd()
    branch = _git("rev-parse", "--abbrev-ref", "HEAD", cwd=cwd) or "no-git"
    sha = _git("rev-parse", "--short", "HEAD", cwd=cwd) or "-------"
    porcelain = _git("status", "--porcelain", "--untracked-files=normal", cwd=cwd) or ""
    dirty = [l[3:].strip() for l in porcelain.splitlines() if l[3:].strip() and not l[3:].strip().startswith(".threads")]
    d = "none" if not dirty else (f"{len(dirty)} file(s): " + ", ".join(dirty[:6]) + (", …" if len(dirty) > 6 else ""))
    return (f"### {local_now()} · {agent} · {machine_name()} · `{branch}`@`{sha}`",
            {"branch": branch, "sha": sha, "dirty": d})
