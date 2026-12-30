"""threadstore.py — thread store v2 (shared by thread.py, thread_hook.py, daily_log.py and the dashboard).

Store:  $DROPBOX_ROOT/projects/<project>/threads/<thread-id>/
          thread.json                                   written once (immutable)
          entries/<YYYYMMDDTHHMMSSZ>-<host>-<agent>-<kind>[-N].md   written once, never rewritten
          requests/<YYYYMMDDTHHMMSSZ>-<host>-<agent>-req-<id>[-N].md  the user's prompts, verbatim (or a summary
                                                        above REQUEST_LIMIT chars); written once, never rewritten
          automated/<…>-auto-<id>[-N].md               prompts that programs wrote (task notices, relays, …), apart
          labels/<…>-label-<id>.json                   says which older requests/ files were such messages
          plan.legacy.md, progress.legacy.md            frozen v1 files of converted threads
Invariants: a file is written once, by the host named in it; publication is atomic and never overwrites;
readers order by filename (not mtime) and skip dotfiles, "conflicted copy", _quarantine/ and zero-byte files;
no index/manifest/lock/db files in the store (caches live outside Dropbox).
"""
from __future__ import annotations

import datetime as _dt
import hashlib
import json
import os
import platform
import re
import subprocess
import sys
import time
from pathlib import Path

FORMAT = 2
ENTRY_RE = re.compile(r"^(?P<utc>\d{8}T\d{6}Z)-(?P<host>[a-z0-9]+)-(?P<agent>[a-z0-9-]+?)-(?P<kind>log|plan|status|handoff)"
                      r"(?:-(?P<n>\d+))?\.md$")
KINDS = ("log", "plan", "status", "handoff")
REQUEST_RE = re.compile(r"^(?P<utc>\d{8}T\d{6}Z)-(?P<host>[a-z0-9]+)-(?P<agent>[a-z0-9-]+?)-req-(?P<id>[0-9a-f]{8})"
                        r"(?:-(?P<n>\d+))?\.md$")
AUTO_RE = re.compile(r"^(?P<utc>\d{8}T\d{6}Z)-(?P<host>[a-z0-9]+)-(?P<agent>[a-z0-9-]+?)-auto-(?P<id>[0-9a-f]{8})"
                     r"(?:-(?P<n>\d+))?\.md$")
LABEL_RE = re.compile(r"^(?P<utc>\d{8}T\d{6}Z)-(?P<host>[a-z0-9]+)-(?P<agent>[a-z0-9-]+?)-label-(?P<id>[0-9a-f]{8})\.json$")
REQUEST_LIMIT = 20000            # prompts longer than this (Python len) are kept as an agent-written summary
SPOOL_RE = re.compile(r"^(?P<ns>\d{20})-(?P<id>[0-9a-f]{8})(?P<local>-local)?(?P<big>-big)?\.json$")
SESSION_FAMILIES = (("antigravity", ("ANTIGRAVITY_CONVERSATION_ID",)), ("claude-code", ("CLAUDE_CODE_SESSION_ID",)),
                    ("codex", ("CODEX_THREAD_ID", "CODEX_SESSION_ID")))
STATUSES = ("active", "parked", "done")
MAX_PATH = 240
SCRATCH_PROJECT = "scratch"      # catch-all store for folders that name no project (not a clone, not under projects/<p>/)
PROJECT_RE = re.compile(r"[A-Za-z0-9._-]+")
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
                         "(workstation | imac | studio | winrig | hpc)")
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


def code_root() -> Path:
    """The folder that holds this machine's clones. Every repo below it has its own project."""
    return (Path.home() / "code").resolve()


def is_container(folder: Path, root: Path | None) -> bool:
    """Home, ~/code, the Dropbox root, projects/ and everything above them hold many projects. A marker in one
    of them would claim every repo and folder below, so it is never written there and never obeyed."""
    broad = [code_root()] + ([(root / "projects").resolve()] if root is not None else [])
    return any(folder == b or folder in b.parents for b in broad)


def repo_name(repo: Path) -> str | None:
    """Project name for a clone: the repo name in its `origin` URL (the same for every clone of it, whatever
    the folder is called), else the main worktree's folder name."""
    url = (_git("config", "--get", "remote.origin.url", cwd=repo) or "").replace("\\", "/").rstrip("/")
    for raw in (re.split(r"[/:]", re.sub(r"/?\.git$", "", url))[-1], repo.name):
        name = re.sub(r"[^A-Za-z0-9._-]+", "-", raw).strip("-._ ")
        try:
            check_name(name)
            return name
        except StoreError:
            continue
    return None


def repo_store(repo: Path, root: Path | None, create: bool) -> "Store | None":
    """An unlinked clone's own project: the existing one with its name (`electrogui` also finds `electro_gui`),
    or with `create` a new one, whose directory `new_thread` makes. None when there is neither."""
    name = repo_name(repo)
    if root is None or name is None or not (root / "projects").is_dir():
        return None

    def pick(names: list[str]) -> str | None:
        same = [p for p in names if re.sub(r"[^a-z0-9]", "", p.lower()) == re.sub(r"[^a-z0-9]", "", name.lower())]
        return name if name in names else (same[0] if len(same) == 1 else None)

    project = pick(known_projects(root))
    if project is None and create:
        project = pick([p.name for p in (root / "projects").iterdir()
                        if p.is_dir() and PROJECT_RE.fullmatch(p.name)]) or name
    return Store((root / "projects" / project / "threads").resolve(), project, "repo") if project else None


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
        if self.via == "repo" and not self.path.is_dir():        # the first thread of a repo creates its project
            if not self.path.parent.parent.is_dir():
                raise StoreError(f"{self.path.parent.parent} is missing (Dropbox not mounted or synced?)")
            self.path.mkdir(parents=True, exist_ok=True)
        base = f"{_dt.date.today().isoformat()}-{host}-{slug}"
        name, n = base, 2
        while True:
            d = self.path / name
            check_path(d / "entries" / ("20260101T000000Z-" + host + "-" + agent + "-plan-99.md"))
            check_path(d / "requests" / ("20260101T000000Z-" + host + "-" + agent + "-req-00000000-99.md"))
            check_path(d / "automated" / ("20260101T000000Z-" + host + "-" + agent + "-auto-00000000-99.md"))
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


def shared_store(path: str) -> Store | None:
    """The shared store at `path`, if it really is <root>/projects/<p>/threads."""
    root = store_root()
    p = Path(path)
    if root is None or p.name != "threads" or p.parent.parent != (root / "projects").resolve() or not p.is_dir():
        return None
    return Store(p, p.parent.name, "thread")


def find_thread(store: Store, ref: str) -> "tuple[Store, Thread]":
    """The thread, looked up in this folder's store and then, for a full id, in the other shared projects: a
    thread stays where it was started even when the conversation runs in another folder."""
    try:
        return store, store.find(ref)
    except StoreError:
        root = store_root()
        if store.local_only or root is None or not PROJECT_RE.fullmatch(ref):
            raise
        hits = [p for p in known_projects(root) if (root / "projects" / p / "threads" / ref / "thread.json").is_file()]
        if not hits:
            raise
        if len(hits) > 1:
            raise StoreError(f"thread {ref!r} exists in projects {', '.join(hits)}; set THREAD_PROJECT to pick one")
        other = Store((root / "projects" / hits[0] / "threads").resolve(), hits[0], "thread")
        return other, other.find(ref)


def ignored_markers(cwd: Path, root: Path | None) -> list[Path]:
    """Markers above `cwd` that sit in a container folder and are therefore not obeyed (for `where`)."""
    return [d / ".threads-project" for d in (cwd, *cwd.parents)
            if is_container(d, root) and (d / ".threads-project").is_file()]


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
    in_code = repo is not None and code_root() in repo.parents
    top = Path(_git("rev-parse", "--show-toplevel", cwd=cwd) or repo).resolve() if in_code else None
    for d in (cwd, *cwd.parents):
        if top is not None and d != top and top not in d.parents:
            break                       # a repo in ~/code has its own project: only a marker inside it counts
        marker = d / ".threads-project"
        if marker.is_file() and not is_container(d, root):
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
    own = repo_store(repo, root, create=False) if repo is not None else None
    if own is not None:
        return own
    dp = default_project()
    if dp:
        if root is None:
            raise StoreError(f"default project {dp!r} is set but the store root is unknown")
        p = root / "projects" / dp / "threads"
        if not p.is_dir():
            raise StoreError(f"default project store {p} does not exist (mirror not synced yet?)")
        return Store(p.resolve(), dp, "default")
    own = repo_store(repo, root, create=True) if in_code else None     # never on HPC: its sync refuses new projects
    if own is not None:
        return own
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


# ---------------------------------------------------------------- messages that programs wrote
# Clients also start turns for messages the user did not type: task notices, other agents' messages, relays from a
# project's coordinator, wake-ups. A prompt counts as automated only if it is nothing but such envelopes AND the
# client's record says that nobody typed it, because a person can paste one. In doubt it stays the user's.
AUTOMATED_TAGS = ("task-notification", "cross-session-message", "agent-message", "relay", "project_claude_message",
                  "coordinator-relay")
RELAYS = ("relay", "project_claude_message", "coordinator-relay")
AUTOMATED_MARK = "[AUTOMATED MESSAGE. NOT FROM THE PERSON.]"        # a tool that starts a turn can put this first
_PREFACE = re.compile(r"A message from this project[^\r\n]{0,40} coordinator session[^\r\n]{0,500}\n\s*(?=<coordinator-relay>)")
_ATTR = re.compile(r'([\w-]+)="([^"]*)"')
_TAG_REST = re.compile(r'(?:[^>"]|"[^"]*")*>')                    # to the end of an opening tag; a quoted value may hold a ">"


def cited_words(body: str) -> list:
    """The user's words that the server copied into a relay, without the relay's own indentation. They stand before
    the note, which its sender wrote and which proves nothing."""
    said, at = [], 0
    while True:
        m = re.compile(r"<(cited|note)(?=[\s>])").search(body, at)
        if not m or m[1] == "note":
            return said
        tag = _TAG_REST.match(body, m.end())
        tag_end = tag.end() - 1 if tag else body.find(">", m.end())
        end = body.find("</cited>", tag_end)
        if tag_end < 0 or end < 0:
            return said
        if [v for k, v in _ATTR.findall(body[m.end():tag_end]) if k == "author"] == ["user"]:
            q = body[tag_end + 1:end]
            if q.startswith("\n"):               # the relay indents them by four more than its own tag
                lead = len(body[:m.start()].rpartition("\n")[2])
                q = "\n".join(re.sub(r"^ {0,%d}" % (lead + 4), "", line) for line in re.sub(r"\n[ \t]*\Z", "", q[1:]).split("\n"))
            said.append(q.replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&"))
        at = end + 8


def automated(text: str):
    """None unless the prompt has the form of a message that programs write; else (kind, [the user's words in it])."""
    rest, kinds, said = text.strip(), [], []
    if rest.startswith(AUTOMATED_MARK) and len(rest.splitlines()) == 1 and len(rest) <= 600:
        return "wake-up", []
    while rest:
        rest = _PREFACE.sub("", rest, count=1) if rest.startswith("A message from this project") else rest
        m = re.match(r"<([a-z_-]+)(?=[ >])", rest)
        tag = m and m[1] in AUTOMATED_TAGS and _TAG_REST.match(rest, m.end())
        if not tag:
            return None
        body, end, after = rest[tag.end():].partition(f"</{m[1]}>")
        if not end:
            return None
        if m[1] in RELAYS:
            if len(re.findall(r"<relay[ >]", body)) > 1:
                return None                     # more than one relay in a frame is not known here
            said += cited_words(body)
        kinds.append(m[1])
        rest = after.strip()
    return (kinds[0], [q for q in said if q.strip()]) if kinds else None


def typed(rec: dict):
    """Whether a person typed this prompt, from the client's own record of the chat; None if that does not say.
    (Claude Code: the hook names the record and the prompt, and the record says where the prompt came from.)"""
    path, pid = rec.get("transcript"), rec.get("prompt_id")
    if not (isinstance(path, str) and isinstance(pid, str) and len(pid) > 8):
        return None
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if pid not in line:
                    continue
                try:
                    d = json.loads(line)
                except (ValueError, RecursionError):
                    continue
                if isinstance(d, dict) and d.get("type") == "user" and d.get("promptId") == pid and "toolUseResult" not in d:
                    kind = d["origin"].get("kind") if isinstance(d.get("origin"), dict) else None
                    if kind in ("task-notification", "peer") or kind is None and d.get("promptSource") == "system":
                        return False
                    if kind == "human":
                        return True             # any other row, such as one about the prompt, does not say
    except OSError:
        pass
    return None


# ---------------------------------------------------------------- request spool (host-local, outside the store)
# The prompt hook writes one immutable JSON file per user prompt under
# <cache>/thread-handoff/spool/<session>/<ns:020d>-<id>[-local][-big].json; thread.py files them into the thread
# it writes to and deletes each spool file once its request record exists. "-big" marks prompts over
# REQUEST_LIMIT; "-local" marks prompts typed in a personal (iCloud, local-only) project, which are only ever
# filed into a local-only store, and the others only into a shared one.
def cache_dir() -> Path:
    return Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "thread-handoff"


def safe_session(session_id: str) -> str:
    return "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in session_id)[:80] or "nosession"


def spool_dir(session_id: str) -> Path:
    return cache_dir() / "spool" / safe_session(session_id)


def env_sessions() -> dict:
    """{client: session id} for every agent client whose id is in this environment. More than one client means a
    nested run: an agent launched by another agent inherits the outer agent's id variable."""
    out = {}
    for client, keys in SESSION_FAMILIES:
        for k in keys:
            if os.environ.get(k):
                out[client] = os.environ[k]
                break
    return out


def spool_prompt(session_id: str, text: str, local_only: bool = False, source: dict | None = None) -> dict:
    """Write one spool file for a user prompt (temp name + rename); return its record."""
    text = text.encode("utf-8", "replace").decode("utf-8")      # lone surrogates cannot be stored as UTF-8
    ns = time.time_ns()
    rec = {"id": os.urandom(4).hex(), "ns": ns,
           "utc": _dt.datetime.fromtimestamp(ns / 1e9, _dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ"),
           "chars": len(text), "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
           "session": session_id, "local_only": bool(local_only), "text": text, **(source or {})}
    d = spool_dir(session_id)
    d.mkdir(parents=True, exist_ok=True)
    name = (f"{ns:020d}-{rec['id']}" + ("-local" if local_only else "")
            + ("-big" if rec["chars"] > REQUEST_LIMIT and not automated(text) else "") + ".json")
    tmp = d / f".tmp-{os.getpid()}-{name}"
    tmp.write_text(json.dumps(rec, ensure_ascii=False), encoding="utf-8")
    os.replace(str(tmp), str(d / name))
    rec["path"] = str(d / name)
    return rec


def spool_files(session_id: str, local_only: bool | None = None) -> list:
    """(match, path) for this session's pending spool files, oldest first; temp/dot files ignored. With
    local_only given, only prompts that may be filed into a store of that kind (personal vs shared)."""
    d = spool_dir(session_id)
    try:
        names = sorted(os.listdir(d))
    except OSError:
        return []
    out = [(m, d / n) for n in names for m in [SPOOL_RE.match(n)] if m]
    if local_only is not None:
        out = [(m, p) for m, p in out if bool(m["local"]) == bool(local_only)]
    return out


def read_spool(path: Path) -> dict:
    rec = json.loads(Path(path).read_text(encoding="utf-8"))
    if not (isinstance(rec, dict) and re.fullmatch(r"[0-9a-f]{8}", str(rec.get("id", "")))
            and re.fullmatch(r"\d{8}T\d{6}Z", str(rec.get("utc", ""))) and isinstance(rec.get("text"), str)):
        raise ValueError(f"malformed spool file {path}")
    return rec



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
        sessions = sorted({re.sub(r"\s+", "", s) for s in env_sessions().values()})
        if sessions:                     # the chat that wrote this, so no other chat's Stop hook takes it as its own
            meta["session"] = " ".join(sessions)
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

    def write_request(self, rec: dict, host: str, agent: str, mode: str = "verbatim", body: str | None = None,
                      source: str | None = None) -> Path:
        """File one user prompt (from a spool record) under requests/. The body is stored exactly as given: no
        normalisation, no newline trimming. With `source` it is an automated message and goes under automated/. An existing record with the same id, sha256 and mode counts as filed."""
        if mode not in ("verbatim", "summary", "cited"):
            raise StoreError(f"unknown request mode {mode}")
        if not (re.fullmatch(r"[0-9a-f]{8}", str(rec.get("id", ""))) and re.fullmatch(r"\d{8}T\d{6}Z", str(rec.get("utc", "")))):
            raise StoreError("malformed request record")
        agent = re.sub(r"[^a-z0-9-]+", "-", agent.lower()).strip("-") or "agent"
        ns = int(rec.get("ns") or 0)
        local = _dt.datetime.fromtimestamp(ns / 1e9).astimezone().strftime("%Y-%m-%d %H:%M %Z") if ns else ""
        meta = {"thread": self.id, "kind": "automated" if source else "request", **({"source": source} if source else {}), "id": rec["id"], "utc": rec["utc"], "local": local,
                "host": host, "agent": agent, "machine": machine_name(),
                "session": re.sub(r"\s+", " ", str(rec.get("session", ""))), "ns": ns,
                "chars": int(rec.get("chars", 0)), "sha256": rec.get("sha256", ""), "mode": mode}
        text = "---\n" + "".join(f"{k}: {v}\n" for k, v in meta.items()) + "---\n" + (rec["text"] if body is None else body)
        rdir, what = self.path / ("automated" if source else "requests"), "auto" if source else "req"
        rdir.mkdir(exist_ok=True)
        for n in range(1, 100):
            p = rdir / (f"{rec['utc']}-{host}-{agent}-{what}-{rec['id']}" + (f"-{n}" if n > 1 else "") + ".md")
            try:
                return publish(p, text)
            except FileExistsError:
                old = read_request_file(p)
                if old and old["meta"].get("sha256") == meta["sha256"] and old["mode"] == mode:
                    return p
        raise StoreError("could not find a free request name")

    def file_prompt(self, rec: dict, host: str, agent: str) -> str:
        """File one spooled prompt as what it is: "request" for the user's, "automated" for a program's. The user's
        words that a relay cites are filed as a request of their own beside it."""
        auto, done = automated(rec["text"]), {k for k in ("requests", "automated") for r in self._records(k, REQUEST_RE if k == "requests" else AUTO_RE)
                                              if r["id"] == rec["id"] and r["mode"] == "verbatim"} if automated(rec["text"]) else set()
        if "requests" in done:                  # an interrupted filing goes on as it began
            auto = None
        elif not done and auto and typed(rec) is not False and (auto[0] != "wake-up" or rec.get("transcript")):
            auto = None
        if not auto:
            self.write_request(rec, host, agent)
            return "request"
        self.write_request(rec, host, agent, source=auto[0])
        if auto[1]:
            words = "\n\n".join(auto[1])
            self.write_request(dict(rec, text=words, chars=len(words), sha256=hashlib.sha256(words.encode("utf-8")).hexdigest()),
                               host, agent, mode="cited")
            return "request"
        return "automated"

    def write_label(self, items: list, host: str, agent: str, reason: str) -> Path:
        """Say later that filed requests were automated messages. Records are never rewritten, so this is a new file
        that names each one by file, sha256 and kind; `requests` and `automated` go by it. Without it all is as before."""
        for it in items:
            if set(it) != {"file", "sha256", "kind"} or not REQUEST_RE.match(it["file"]):
                raise StoreError("malformed label")
        agent = re.sub(r"[^a-z0-9-]+", "-", agent.lower()).strip("-") or "agent"
        d = self.path / "labels"
        d.mkdir(exist_ok=True)
        now = _dt.datetime.now(_dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        return publish(d / f"{now}-{host}-{agent}-label-{os.urandom(4).hex()}.json",
                       json.dumps({"thread": self.id, "label": "automated", "reason": reason, "items": items}, indent=1, ensure_ascii=False) + "\n")

    def labels(self) -> dict:
        """{(request file, sha256): kind} for the filed requests that were labelled automated later."""
        out = {}
        try:
            names = sorted(os.listdir(self.path / "labels"))
        except OSError:
            return out
        for n in names:
            if LABEL_RE.match(n):
                try:
                    d = json.loads((self.path / "labels" / n).read_text(encoding="utf-8"))
                    if d["label"] == "automated" and d["thread"] == self.id:
                        out.update({(i["file"], i["sha256"]): i["kind"] for i in d["items"]
                                    if re.fullmatch(r"[0-9a-f]{64}", i["sha256"]) and re.fullmatch(r"[a-z_-]{1,40}", i["kind"])})
                except (OSError, ValueError, KeyError, TypeError, RecursionError):
                    continue                    # unreadable: those stay the user's
        return out

    @staticmethod
    def _label(labels: dict, r: dict):
        """The label's kind, if it names this file with the bytes it has and was filed with."""
        sha = hashlib.sha256(r["body"].encode("utf-8")).hexdigest()
        return labels.get((r["file"], sha)) if sha == r["meta"].get("sha256") else None

    def requests(self) -> list:
        """The user's prompts, oldest first (by prompt time, then submission ns). A request labelled automated later
        is left out, or gives only the user's words that it cites."""
        labels, out = self.labels(), []
        for r in self._records("requests", REQUEST_RE):
            if labels and self._label(labels, r):
                auto = automated(r["body"])
                if auto and auto[1]:
                    r["body"], r["mode"] = "\n\n".join(auto[1]), "cited"
                    r["chars"] = len(r["body"])
                elif auto:
                    continue
            out.append(r)
        return out

    def automated(self) -> list:
        """Messages that programs wrote, oldest first; `source` says which kind."""
        labels, out = self.labels(), self._records("automated", AUTO_RE)
        for r in self._records("requests", REQUEST_RE) if labels else ():
            kind = self._label(labels, r)
            if kind and automated(r["body"]):
                r["source"] = kind
                out.append(r)
        out.sort(key=lambda r: (r["utc"], r["ns"], r["file"]))
        return out

    def _records(self, folder: str, name: re.Pattern) -> list:
        rdir = self.path / folder
        try:
            names = os.listdir(rdir)
        except OSError:
            return []
        out = []
        for n in names:
            if n.startswith(".") or "conflicted copy" in n or not name.match(n):
                continue
            r = read_request_file(rdir / n)
            if r:
                out.append(r)
        out.sort(key=lambda r: (r["utc"], r["ns"], r["file"]))
        return out


def read_request_file(p: Path) -> dict | None:
    """Read a request record byte-exactly (newline="" keeps \\r\\n and lone \\r as stored)."""
    try:
        if p.stat().st_size == 0:
            return None
        with open(p, encoding="utf-8", errors="replace", newline="") as fh:
            meta, body = split_front_matter(fh.read())
    except OSError:
        return None
    try:
        ns, chars = int(meta.get("ns") or 0), int(meta.get("chars") or 0)
    except ValueError:
        ns, chars = 0, 0
    return {"file": p.name, "path": str(p), "meta": meta, "body": body, "id": meta.get("id", ""),
            "utc": meta.get("utc", ""), "ns": ns, "chars": chars, "mode": meta.get("mode", "verbatim"),
            "host": meta.get("host", ""), "agent": meta.get("agent", ""), "local": meta.get("local", ""),
            "source": meta.get("source", "")}


def stamp_line(agent: str, repo_cwd: Path | None = None) -> tuple[str, dict]:
    cwd = repo_cwd or Path.cwd()
    branch = _git("rev-parse", "--abbrev-ref", "HEAD", cwd=cwd) or "no-git"
    sha = _git("rev-parse", "--short", "HEAD", cwd=cwd) or "-------"
    porcelain = _git("status", "--porcelain", "--untracked-files=normal", cwd=cwd) or ""
    dirty = [l[3:].strip() for l in porcelain.splitlines() if l[3:].strip() and not l[3:].strip().startswith(".threads")]
    d = "none" if not dirty else (f"{len(dirty)} file(s): " + ", ".join(dirty[:6]) + (", …" if len(dirty) > 6 else ""))
    return (f"### {local_now()} · {agent} · {machine_name()} · `{branch}`@`{sha}`",
            {"branch": branch, "sha": sha, "dirty": d})
