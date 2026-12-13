#!/usr/bin/env python3
"""daily_log.py — one human-readable HTML page per day, built from every thread's progress.md.

The thread-handoff agents write stamped log entries (`### 2026-09-06 14:22 EDT · codex · mbp · …`)
into <repo>/.threads/<slug>/progress.md. This script collects those entries across the repos listed
in the shared config, groups them by day, optionally asks a local coding agent (claude -p / codex exec)
for a short narrative, and renders <daily-log-dir>/YYYY-MM-DD.html plus index.html.

Everything lives in ONE Dropbox folder so every machine sees the same config and pages:

    <Dropbox>/agent-daily-log/
    ├── config.json            repos to include, narrator, schedule   (shared by all machines)
    ├── index.html             all days, newest first
    ├── latest.html            redirects to today's page
    ├── 2026-09-06.html        one page per day
    └── narratives/2026-09-06.md   the LLM-written summary (input to the page; regenerated when entries change)

Commands
  daily_log.py init                     create the folder + config.json (auto-detects the Dropbox root)
  daily_log.py add-repo [path]          add a repo (default: the current one) to config.json
  daily_log.py config                   show resolved paths and config
  daily_log.py json [--date D]          the day's aggregated data as JSON (what the narrator sees)
  daily_log.py render [--date D] [--all]   (re)build day pages + index; default: today and yesterday
  daily_log.py narrate [--date D] [--force] write the narrative with the configured narrator, then render
  daily_log.py tick                     what the scheduler runs hourly: render, and narrate when it is time
  daily_log.py install-schedule         macOS launchd job (hourly tick) on THIS machine; marks it the orchestrator

Overrides: DAILY_LOG_DIR (skip Dropbox detection), THREAD_HANDOFF_DIR (threads folder name).

Thread store v2: a config entry may name a project store (`projects/<project>`); its threads are read
through thread-handoff's threadstore.py (frozen *.legacy.md history + append-only entries/). v1 repos
(<repo>/.threads/<slug>/{plan,progress}.md) are still read as before.
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import html
import json
import os
import platform
import re
import shutil
import subprocess
import sys
from collections import Counter
from pathlib import Path

THREADS_DIRNAME = os.environ.get("THREAD_HANDOFF_DIR", ".threads")
for _d in (Path(__file__).resolve().parent.parent.parent / "thread-handoff" / "scripts",
           Path.home() / ".agents" / "skills" / "thread-handoff" / "scripts"):
    if (_d / "threadstore.py").exists():
        sys.path.insert(0, str(_d))
        break
try:
    import threadstore as ts  # thread store v2 reader
except ImportError:  # pragma: no cover
    ts = None
DEFAULT_SUBDIR = "agent-daily-log"
LAUNCHD_LABEL = "com.thread-handoff.daily-log"

DEFAULT_CONFIG = {
    "owner": "",
    "repos": [],
    "narrator": "claude",          # claude | codex | none
    "narrator_model": "",          # optional model name/alias for the narrator
    "narrate_hour": 22,            # local hour after which tick writes the day's narrative
    "max_narrations_per_day": 3,   # re-narrate when entries change, but bound the cost
    "orchestrator_machine": "",    # only this machine runs `tick`; set by install-schedule
    "timeline": True,
}

STAMP_RE = re.compile(
    r"^###\s+(?P<date>\d{4}-\d{2}-\d{2})\s+(?P<time>\d{1,2}:\d{2})"
    r"(?:\s+(?P<tz>[A-Za-z]{2,5}|[+-]\d{2}:?\d{2}))?"
    r"\s*·\s*(?P<agent>[^·]+?)\s*·\s*(?P<machine>[^·]+?)(?:\s*·\s*(?P<extra>.*?))?\s*$"
)
LOOSE_STAMP_RE = re.compile(
    r"^###\s+(?P<date>\d{4}-\d{2}-\d{2})(?P<label>.*?)"
    r"\s*·\s*(?P<agent>[^·]+?)\s*·\s*(?P<machine>[^·]+?)(?:\s*·\s*(?P<extra>.*?))?\s*$"
)
DECISION_RE = re.compile(r"^-\s+(?P<date>\d{4}-\d{2}-\d{2})\s*·\s*(?P<text>.+)$")
LIST_ITEM_RE = re.compile(r"^[-*+]\s+(?P<body>.*)$")
ENTRY_METADATA_RE = re.compile(r"^(?:Updated|Repo state):\s", re.I)


# ====================================================================== locating
def machine_name() -> str:
    if os.environ.get("THREAD_HANDOFF_MACHINE"):
        return os.environ["THREAD_HANDOFF_MACHINE"]
    node = re.sub(r"\.(local|lan|home|localdomain)$", "", platform.node() or "unknown")
    return node.split(".")[0] or "unknown"


def dropbox_roots() -> dict[str, Path]:
    """Dropbox writes ~/.dropbox/info.json with the folder of each linked account."""
    roots: dict[str, Path] = {}
    for candidate in (Path.home() / ".dropbox" / "info.json", Path.home() / ".dropbox-dist" / "info.json"):
        try:
            info = json.loads(candidate.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        for kind, val in info.items():
            p = val.get("path") if isinstance(val, dict) else None
            if p and Path(p).is_dir():
                roots[kind] = Path(p)
    return roots


def log_dir(create: bool = False) -> Path:
    env = os.environ.get("DAILY_LOG_DIR")
    if env:
        d = Path(env).expanduser()
    else:
        roots = dropbox_roots()
        root = roots.get("business") or roots.get("personal")
        if root is None:
            sys.exit(
                "Could not find a Dropbox folder (~/.dropbox/info.json missing). "
                "Set DAILY_LOG_DIR=/path/to/agent-daily-log and re-run."
            )
        d = root / DEFAULT_SUBDIR
    if create:
        (d / "narratives").mkdir(parents=True, exist_ok=True)
    return d


def config_path(d: Path) -> Path:
    return d / "config.json"


def load_config(d: Path) -> dict:
    cfg = dict(DEFAULT_CONFIG)
    try:
        cfg.update(json.loads(config_path(d).read_text(encoding="utf-8")))
    except FileNotFoundError:
        pass
    except ValueError as exc:
        sys.exit(f"{config_path(d)} is not valid JSON: {exc}")
    return cfg


def save_config(d: Path, cfg: dict) -> None:
    d.mkdir(parents=True, exist_ok=True)
    config_path(d).write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")


def resolve_repo(entry: str) -> Path | None:
    """Config entries may be absolute, ~-relative, or relative to a Dropbox root (portable across machines)."""
    p = Path(entry).expanduser()
    if p.is_absolute():
        return p if p.is_dir() else None
    for root in dropbox_roots().values():
        if (root / entry).is_dir():
            return root / entry
    return None


def portable_repo_entry(path: Path) -> str:
    path = path.resolve()
    for root in dropbox_roots().values():
        try:
            return str(path.relative_to(root.resolve()))
        except ValueError:
            continue
    return str(path)


def local_only_repo(root: Path) -> bool:
    """A local-only thread marker excludes this directory and all descendants."""
    root = root.resolve()
    names = {".threads", THREADS_DIRNAME}
    return any((parent / name / ".local-only").exists()
               for parent in (root, *root.parents) for name in names)


# ====================================================================== parsing
def parse_progress(path: Path) -> dict:
    out = {"title": path.parent.name, "current": {}, "entries": []}
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return out
    lines = text.splitlines()
    in_log = False
    cur: dict | None = None
    current_key: str | None = None
    paragraph_break = True
    for line in lines:
        if line.startswith("# "):
            out["title"] = re.sub(r"^Progress\s*[—-]\s*", "", line[2:].strip())
            continue
        if line.startswith("## Log"):
            in_log = True
            current_key = None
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
            cur = {
                "date": m["date"],
                "time": m["time"].zfill(5),
                "tz": m["tz"] or "",
                "agent": m["agent"].strip(),
                "machine": m["machine"].strip(),
                "extra": (m["extra"] or "").strip(),
                "bullets": [],
            }
            out["entries"].append(cur)
            paragraph_break = True
            continue
        if line.startswith("### "):
            loose = LOOSE_STAMP_RE.match(line)
            if loose:
                label = loose["label"].strip()
                cur = {
                    "date": loose["date"],
                    "time": "",
                    "tz": "",
                    "agent": loose["agent"].strip(),
                    "machine": loose["machine"].strip(),
                    "extra": " · ".join(x for x in (label, (loose["extra"] or "").strip()) if x),
                    "bullets": [],
                }
            else:  # a heading that isn't a stamp: retain it as an untimed entry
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
            # Claude Code sometimes writes prose, tables, or fenced code directly below a
            # stamp while Codex generally writes list items. Normalize both into the same
            # list-of-notes representation instead of silently dropping the prose form.
            if s.startswith("```"):
                paragraph_break = True
                continue
            if paragraph_break or not cur["bullets"]:
                cur["bullets"].append(s)
            else:
                cur["bullets"][-1] += " " + s
            paragraph_break = False
    return out


def parse_plan(path: Path) -> dict:
    out = {"title": path.parent.name, "status": "?", "steps_done": 0, "steps_total": 0, "decisions": [], "goal": ""}
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return out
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


def _git(*args: str, cwd: Path | None = None, timeout: float = 1.0) -> str | None:
    try:
        out = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, timeout=timeout)
        return out.stdout.strip() if out.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired):
        return None


def main_worktree_root(start: Path) -> Path:
    """Resolve durable thread storage from Git metadata, including external worktrees."""
    start = start.resolve()
    top = _git("rev-parse", "--show-toplevel", cwd=start)
    if not top:
        return start
    common = _git("rev-parse", "--path-format=absolute", "--git-common-dir", cwd=start)
    if not common:
        common = _git("rev-parse", "--git-common-dir", cwd=start)
    if common:
        git_dir = Path(common)
        if not git_dir.is_absolute():
            git_dir = start / git_dir
        git_dir = git_dir.resolve()
        if git_dir.name == ".git":
            return git_dir.parent
    # Also support a repository initialized with --separate-git-dir.
    listing = _git("worktree", "list", "--porcelain", cwd=start) or ""
    first = listing.split("\n\n", 1)[0].splitlines()
    if first and first[0].startswith("worktree ") and "bare" not in first:
        return Path(first[0][9:]).resolve()
    return Path(top).resolve()


def is_v2_project(root: Path) -> bool:
    return ts is not None and root.parent.name == "projects" and (root / "threads").is_dir()


def is_v2_thread(folder: Path) -> bool:
    return ts is not None and any((folder / n).exists() for n in ("thread.json", "entries", "progress.legacy.md"))


def thread_record(folder: Path) -> dict:
    """One thread's read model (v1 or v2) with the keys collect() and the dashboard use."""
    folder = Path(folder)
    if is_v2_thread(folder):
        v = ts.Thread(folder).view()
        rec = {k: v[k] for k in ("title", "status", "goal", "steps_done", "steps_total", "current", "entries", "decisions")}
        rec.update(slug=folder.name, progress_path=str(folder), plan_path=str(folder), format=2)
        return rec
    prog, plan = folder / "progress.md", folder / "plan.md"
    pr = parse_progress(prog) if prog.exists() else {"title": folder.name, "current": {}, "entries": []}
    pl = parse_plan(plan) if plan.exists() else {"title": pr["title"], "status": "?", "steps_done": 0, "steps_total": 0, "decisions": [], "goal": ""}
    return {"slug": folder.name, "title": pl["title"] if plan.exists() else pr["title"], "status": pl["status"],
            "goal": pl["goal"], "steps_done": pl["steps_done"], "steps_total": pl["steps_total"],
            "current": pr["current"], "entries": pr["entries"], "decisions": pl["decisions"],
            "progress_path": str(prog), "plan_path": str(plan), "format": 1}


def thread_text(folder: Path) -> str:
    """Plain-text view of a thread for display (v2: latest plan + merged log; v1: the two files)."""
    folder = Path(folder)
    if is_v2_thread(folder):
        v = ts.Thread(folder).view()
        lines = ["current state", "=============", ""] + [f"- {k}: {x}" for k, x in v["current"].items()]
        lines += ["", "plan (latest)", "=============", "", v["plan_text"].strip(), "", "log", "===", ""]
        for e in v["entries"]:
            lines.append("### " + " · ".join(x for x in (f"{e['date']} {e['time']} {e['tz']}".strip(), e["agent"], e["machine"], e["extra"]) if x))
            lines += [f"- {b}" for b in e["bullets"]] + [""]
        return "\n".join(lines)
    out = ""
    for name in ("progress.md", "plan.md"):
        p = folder / name
        if p.exists():
            out += f"\n{name}\n{'=' * len(name)}\n\n{p.read_text(errors='replace')}\n"
    return out


def thread_folders(root: Path) -> list[Path]:
    """Main records win slug clashes; also discover legacy linked-worktree records."""
    root = root.resolve()
    if is_v2_project(root):
        return ts.Store(root / "threads", root.name, "config").thread_dirs()
    if local_only_repo(root) or local_only_repo(main_worktree_root(root)):
        return []
    roots = [root]
    # Registered worktrees include Codex's external worktree location.
    listing = _git("worktree", "list", "--porcelain", cwd=root) or ""
    roots.extend(Path(line[9:]) for line in listing.splitlines() if line.startswith("worktree "))
    # Keep orphaned legacy Claude folders discoverable after Git registration is gone.
    roots.extend(sorted((root / ".claude" / "worktrees").glob("*")))
    seen_roots, seen_slugs, folders = set(), set(), []
    for source in roots:
        source = source.resolve()
        if source in seen_roots or local_only_repo(source):
            continue
        seen_roots.add(source)
        tdir = source / THREADS_DIRNAME
        if not tdir.is_dir():
            continue
        for folder in sorted(tdir.iterdir()):
            if (not folder.is_dir() or folder.name.startswith(".") or folder.name in seen_slugs
                    or not any((folder / f).exists() for f in ("plan.md", "progress.md"))):
                continue
            seen_slugs.add(folder.name)
            folders.append(folder)
    return folders


def collect(cfg: dict) -> tuple[list[dict], list[str]]:
    repos, missing = [], []
    for entry in cfg.get("repos", []):
        root = resolve_repo(entry)
        if root is None:
            missing.append(entry)
            continue
        if local_only_repo(root) or local_only_repo(main_worktree_root(root)):
            continue
        threads = []
        for folder in thread_folders(root):
            if is_v2_thread(folder):
                rec = thread_record(folder)
                threads.append({k: rec[k] for k in ("slug", "title", "status", "goal", "steps_done", "steps_total",
                                                    "current", "entries", "decisions")})
                continue
            prog, plan = folder / "progress.md", folder / "plan.md"
            if not prog.exists() and not plan.exists():
                continue
            pr = parse_progress(prog) if prog.exists() else {"title": folder.name, "current": {}, "entries": []}
            pl = parse_plan(plan) if plan.exists() else {"title": pr["title"], "status": "?", "steps_done": 0, "steps_total": 0, "decisions": [], "goal": ""}
            threads.append(
                {
                    "slug": folder.name,
                    "title": pl["title"] if plan.exists() else pr["title"],
                    "status": pl["status"],
                    "goal": pl["goal"],
                    "steps_done": pl["steps_done"],
                    "steps_total": pl["steps_total"],
                    "current": pr["current"],
                    "entries": pr["entries"],
                    "decisions": pl["decisions"],
                }
            )
        repos.append({"name": root.name, "entry": entry, "path": str(root), "threads": threads})
    return repos, missing


def all_dates(repos: list[dict]) -> list[str]:
    dates = set()
    for r in repos:
        for t in r["threads"]:
            dates.update(e["date"] for e in t["entries"] if e["date"])
            dates.update(d["date"] for d in t["decisions"])
    return sorted(dates)


def day_view(repos: list[dict], date: str) -> dict:
    view = {"date": date, "repos": [], "timeline": [], "stats": {}}
    agents, machines, times = Counter(), Counter(), []
    n_threads = n_entries = 0
    for r in repos:
        rthreads = []
        for t in r["threads"]:
            entries = sorted((e for e in t["entries"] if e["date"] == date), key=lambda e: e["time"])
            decisions = [d for d in t["decisions"] if d["date"] == date]
            if not entries and not decisions:
                continue
            n_threads += 1
            n_entries += len(entries)
            for e in entries:
                agents[e["agent"]] += 1
                machines[e["machine"]] += 1
                if e["time"]:
                    times.append(e["time"])
                view["timeline"].append(
                    {
                        "time": e["time"], "agent": e["agent"], "machine": e["machine"],
                        "repo": r["name"], "thread": t["title"], "slug": t["slug"], "bullets": e["bullets"],
                    }
                )
            rthreads.append({**{k: v for k, v in t.items() if k not in ("entries", "decisions")}, "entries": entries, "decisions": decisions})
        if rthreads:
            view["repos"].append({"name": r["name"], "path": r["path"], "entry": r["entry"], "threads": rthreads})
    view["timeline"].sort(key=lambda x: x["time"])
    view["stats"] = {
        "repos": len(view["repos"]), "threads": n_threads, "entries": n_entries,
        "agents": dict(agents.most_common()), "machines": dict(machines.most_common()),
        "first": min(times) if times else "", "last": max(times) if times else "",
    }
    return view


def view_hash(view: dict) -> str:
    payload = json.dumps([(r["name"], t["slug"], e) for r in view["repos"] for t in r["threads"] for e in t["entries"]], sort_keys=True)
    return hashlib.sha1(payload.encode("utf-8")).hexdigest()[:12]


# ====================================================================== narrative
def narrative_path(d: Path, date: str) -> Path:
    return d / "narratives" / f"{date}.md"


def read_narrative(path: Path) -> tuple[dict, str]:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return {}, ""
    m = re.match(r"^---\n(.*?)\n---\n?(.*)$", text, re.S)
    if not m:
        return {}, text.strip()
    meta = {}
    for line in m.group(1).splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            meta[k.strip()] = v.strip()
    return meta, m.group(2).strip()


def build_prompt(view: dict, cfg: dict) -> str:
    owner = cfg.get("owner") or "the user"
    lines = [
        f"You are writing {owner}'s end-of-day work log for {pretty_date(view['date'])}.",
        "Input: the log entries that coding agents (Claude Code and Codex) appended to per-thread progress files today,",
        "grouped by repository and thread, plus each thread's current Next action.",
        "",
        "Write in Markdown, for a human skimming this tomorrow morning:",
        "1. One paragraph (3–6 sentences): what got done today and where each piece of work stands. Name repos and threads.",
        "   Mention which agent or machine only when it matters (e.g. work split across machines, or an agent hit a wall).",
        "2. A line `**Open loops**` followed by up to 6 bullets: next actions, blockers, and questions waiting on " + owner + ".",
        "3. If decisions were recorded, a line `**Decisions**` followed by one bullet each, with the reason.",
        "Be specific and plain. Do not invent anything that is not in the input. Do not add headings, greetings, or commentary.",
        "This is a read-only summarization task: do not use tools, do not create or edit files. Reply with the Markdown only.",
        "",
        "=== INPUT ===",
    ]
    for r in view["repos"]:
        lines.append(f"\n## Repo: {r['name']}")
        for t in r["threads"]:
            steps = f" · steps {t['steps_done']}/{t['steps_total']}" if t["steps_total"] else ""
            lines.append(f"\n### Thread: {t['title']}  [{t['status']}{steps}]")
            if t.get("goal"):
                lines.append(f"Goal: {t['goal']}")
            for e in t["entries"]:
                when = e["time"] or "time unknown"
                lines.append(f"- {when} · {e['agent']} · {e['machine']}")
                for b in e["bullets"]:
                    lines.append(f"    - {b}")
            for dcs in t["decisions"]:
                lines.append(f"- DECISION: {dcs['text']}")
            nxt = t["current"].get("next action")
            blk = t["current"].get("blockers")
            if nxt:
                lines.append(f"Next action: {nxt}")
            if blk and blk.lower() not in ("none", "-", ""):
                lines.append(f"Blockers: {blk}")
    return "\n".join(lines) + "\n"


TOOL_DIRS = [
    "/opt/homebrew/bin", "/usr/local/bin", "~/.local/bin", "~/.npm-global/bin", "~/.bun/bin", "~/.volta/bin",
    "~/.claude/local", "~/.codex/bin", "~/.nvm/versions/node/*/bin", "/opt/homebrew/opt/node/bin",
]


def find_tool(name: str) -> str | None:
    """shutil.which, then the usual install spots — launchd jobs run with a minimal PATH."""
    found = shutil.which(name)
    if found:
        return found
    import glob as _glob
    for pattern in TOOL_DIRS:
        for d in sorted(_glob.glob(os.path.expanduser(pattern)), reverse=True):
            cand = Path(d) / name
            if cand.is_file() and os.access(cand, os.X_OK):
                return str(cand)
    return None


def run_narrator(cfg: dict, prompt: str, workdir: Path) -> str | None:
    narrator = (cfg.get("narrator") or "none").lower()
    model = cfg.get("narrator_model") or ""
    env = {**os.environ, "THREAD_HANDOFF_DISABLE": "1"}
    try:
        if narrator == "claude":
            exe = find_tool("claude")
            if not exe:
                print("narrator: `claude` not found (PATH or usual install dirs)", file=sys.stderr)
                return None
            cmd = [exe, "-p", "Follow the instructions in the piped input exactly and reply with the Markdown only.",
                   "--output-format", "text", "--max-turns", "1", "--disallowedTools", "*",
                   "--append-system-prompt", "You are a summarizer. You have no tools. Output Markdown only."]
            if model:
                cmd += ["--model", model]
            res = subprocess.run(cmd, input=prompt, capture_output=True, text=True, timeout=240, cwd=str(workdir), env=env)
        elif narrator == "codex":
            exe = find_tool("codex")
            if not exe:
                print("narrator: `codex` not found (PATH or usual install dirs)", file=sys.stderr)
                return None
            out_file = workdir / ".codex-last-message.txt"
            cmd = [exe, "exec", "--skip-git-repo-check", "--ephemeral", "-C", str(workdir),
                   "--output-last-message", str(out_file)]
            if model:
                cmd += ["-m", model]
            cmd.append("-")
            res = subprocess.run(cmd, input=prompt, capture_output=True, text=True, timeout=240, cwd=str(workdir), env=env)
            if out_file.exists():
                text = out_file.read_text(encoding="utf-8").strip()
                out_file.unlink(missing_ok=True)
                if text:
                    return text
        else:
            return None
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(f"narrator failed: {exc}", file=sys.stderr)
        return None
    if res.returncode != 0:
        print(f"narrator exited {res.returncode}: {res.stderr.strip()[:500]}", file=sys.stderr)
        return None
    text = res.stdout.strip()
    return text or None


def narrate(d: Path, cfg: dict, view: dict, force: bool = False) -> bool:
    """Write narratives/<date>.md if needed. Returns True when a new narrative was written."""
    if not view["repos"]:
        return False
    path = narrative_path(d, view["date"])
    meta, _ = read_narrative(path)
    h = view_hash(view)
    runs = int(meta.get("runs", "0") or 0)
    if not force:
        if meta.get("hash") == h:
            return False
        if runs >= int(cfg.get("max_narrations_per_day", 3)):
            return False
    prompt = build_prompt(view, cfg)
    text = run_narrator(cfg, prompt, d)
    if not text:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    stamp = dt.datetime.now().astimezone().strftime("%Y-%m-%d %H:%M %Z")
    front = f"---\ndate: {view['date']}\nhash: {h}\nruns: {runs + 1}\nnarrator: {cfg.get('narrator')}\nmachine: {machine_name()}\ngenerated: {stamp}\n---\n"
    path.write_text(front + text.strip() + "\n", encoding="utf-8")
    return True


# ====================================================================== rendering
CSS = """
:root{--bg:#f7f6f3;--card:#ffffff;--ink:#1f2328;--muted:#6b7280;--line:#e5e3dd;--accent:#a3512b;
--claude:#c2410c;--claude-bg:#fdebe2;--codex:#0f766e;--codex-bg:#dcf3f0;--chip:#eceae5;--link:#8a3f1f;}
@media (prefers-color-scheme:dark){:root{--bg:#15171a;--card:#1e2126;--ink:#e6e6e6;--muted:#9aa0a6;--line:#2c3036;
--accent:#e0956f;--claude:#f2a482;--claude-bg:#3a2419;--codex:#7dd3c8;--codex-bg:#12332f;--chip:#2a2e34;--link:#e8a987;}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",Helvetica,Arial,sans-serif}
main{max-width:920px;margin:0 auto;padding:28px 20px 60px}a{color:var(--link)}
header{display:flex;flex-wrap:wrap;align-items:baseline;justify-content:space-between;gap:8px 16px;margin-bottom:6px}
h1{font-size:26px;margin:0;letter-spacing:-.01em}nav a{margin-left:14px;font-size:14px;text-decoration:none}
.summary{color:var(--muted);margin:0 0 18px}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:16px 18px;margin:14px 0}
.narrative{border-left:4px solid var(--accent)}.narrative p{margin:0 0 10px}.narrative ul{margin:4px 0 10px 18px;padding:0}
.narrative .meta{color:var(--muted);font-size:12px;margin-top:8px}
h2{font-size:18px;margin:26px 0 8px}h3{font-size:16px;margin:0}
.repo h3{display:flex;align-items:baseline;gap:10px}.repo h3 small{color:var(--muted);font-weight:normal;font-size:12px;overflow-wrap:anywhere}
.thread{border-top:1px solid var(--line);padding:12px 0 4px;margin-top:12px}.thread:first-of-type{border-top:0;margin-top:6px}
.thread-head{display:flex;flex-wrap:wrap;align-items:baseline;gap:8px}.thread-head .t{font-weight:600}
.status{font-size:11px;text-transform:uppercase;letter-spacing:.04em;padding:1px 7px;border-radius:999px;background:var(--chip);color:var(--muted)}
.status.active{color:var(--codex);background:var(--codex-bg)}.status.done{opacity:.7}
.steps{font-size:12px;color:var(--muted)}
.entry{display:grid;grid-template-columns:52px 1fr;gap:6px 12px;margin:8px 0}.entry .when{color:var(--muted);font-variant-numeric:tabular-nums;font-size:13px;padding-top:2px}
.entry ul{margin:2px 0 0 18px;padding:0}.entry li{margin:1px 0}
.chip{display:inline-block;font-size:11px;padding:1px 7px;border-radius:999px;background:var(--chip);color:var(--muted);margin-right:4px;vertical-align:1px}
.extra{color:var(--muted);font-size:12px}
.chip.agent-claude-code{background:var(--claude-bg);color:var(--claude)}.chip.agent-codex{background:var(--codex-bg);color:var(--codex)}
.next{margin:6px 0 4px;font-size:14px}.next b{color:var(--muted);font-weight:600}
.decision{font-size:14px;margin:4px 0}.decision b{color:var(--accent)}
code{font:12.5px/1.4 ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;background:var(--chip);padding:1px 5px;border-radius:4px;overflow-wrap:anywhere}
table{width:100%;border-collapse:collapse;font-size:14px}td,th{text-align:left;padding:6px 8px;border-top:1px solid var(--line);vertical-align:top}th{color:var(--muted);font-weight:600;font-size:12px;border-top:0}
td.when{white-space:nowrap;color:var(--muted);font-variant-numeric:tabular-nums}td.what{overflow-wrap:anywhere}
.empty{color:var(--muted);font-style:italic}
.months h2{margin-top:22px}.days{list-style:none;padding:0;margin:0}.days li{display:grid;grid-template-columns:190px 1fr;gap:12px;padding:8px 0;border-top:1px solid var(--line)}
.days li:first-child{border-top:0}.days .counts{color:var(--muted);font-size:13px}.days .preview{color:var(--ink)}
@media (max-width:600px){.entry{grid-template-columns:1fr}.days li{grid-template-columns:1fr}}
footer{margin-top:40px;color:var(--muted);font-size:12px}
"""


def esc(s: str) -> str:
    return html.escape(s, quote=True)


def inline_md(s: str) -> str:
    s = esc(s)
    s = re.sub(r"`([^`]+)`", r"<code>\1</code>", s)
    s = re.sub(r"\*\*([^*]+)\*\*", r"<b>\1</b>", s)
    return s


def md_to_html(md: str) -> str:
    out, in_list, para = [], False, []

    def flush_para():
        if para:
            out.append("<p>" + inline_md(" ".join(para)) + "</p>")
            para.clear()

    for line in md.splitlines():
        s = line.strip()
        if s.startswith(("- ", "* ")):
            flush_para()
            if not in_list:
                out.append("<ul>")
                in_list = True
            out.append("<li>" + inline_md(s[2:]) + "</li>")
            continue
        if in_list:
            out.append("</ul>")
            in_list = False
        if not s:
            flush_para()
        elif s.startswith("#"):
            flush_para()
            out.append("<p><b>" + inline_md(s.lstrip("# ")) + "</b></p>")
        else:
            para.append(s)
    flush_para()
    if in_list:
        out.append("</ul>")
    return "\n".join(out)


def chip(kind: str, value: str) -> str:
    cls = f"chip {kind}-{re.sub(r'[^a-z0-9]+', '-', value.lower())}"
    return f'<span class="{cls}">{esc(value)}</span>'


def pretty_date(date: str) -> str:
    try:
        d = dt.date.fromisoformat(date)
    except ValueError:
        return date
    return f"{d.strftime('%A')}, {d.strftime('%B')} {d.day}, {d.year}"


def summary_line(view: dict) -> str:
    s = view["stats"]
    if not s["entries"]:
        return "No agent activity recorded."
    parts = [
        f"{s['repos']} repo{'s' if s['repos'] != 1 else ''}",
        f"{s['threads']} thread{'s' if s['threads'] != 1 else ''}",
        f"{s['entries']} entr{'ies' if s['entries'] != 1 else 'y'}",
    ]
    if s["first"]:
        parts.append(f"{s['first']}–{s['last']}")
    agents = ", ".join(f"{a} ×{n}" for a, n in s["agents"].items())
    machines = ", ".join(f"{m} ×{n}" for m, n in s["machines"].items())
    return " · ".join(parts) + f" · agents: {agents} · machines: {machines}"


def page(title: str, body: str, extra_head: str = "") -> str:
    return (
        "<!doctype html>\n<html lang=\"en\"><head><meta charset=\"utf-8\">"
        f"<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\"><title>{esc(title)}</title>{extra_head}"
        f"<style>{CSS}</style></head><body><main>{body}</main></body></html>\n"
    )


def render_day(view: dict, prev_date: str | None, next_date: str | None, narrative: tuple[dict, str], cfg: dict) -> str:
    date = view["date"]
    nav = []
    nav.append(f'<a href="{prev_date}.html">← {prev_date}</a>' if prev_date else "")
    nav.append('<a href="index.html">all days</a>')
    nav.append(f'<a href="{next_date}.html">{next_date} →</a>' if next_date else "")
    body = [f"<header><h1>{esc(pretty_date(date))}</h1><nav>{''.join(nav)}</nav></header>", f'<p class="summary">{esc(summary_line(view))}</p>']

    meta, text = narrative
    if text:
        gen = f"{meta.get('narrator', '')} · {meta.get('generated', '')} on {meta.get('machine', '')}".strip(" ·")
        if meta.get("hash") and meta["hash"] != view_hash(view):
            gen = (gen + " · source notes changed since this summary").strip(" ·")
        body.append(f'<section class="card narrative">{md_to_html(text)}<div class="meta">narrative by {esc(gen)}</div></section>')
    elif view["repos"]:
        body.append('<section class="card narrative"><p class="empty">No narrative yet — written automatically after '
                    f"{int(cfg.get('narrate_hour', 22)):02d}:00, or run <code>daily_log.py narrate --date {esc(date)}</code>.</p></section>")

    if not view["repos"]:
        body.append('<p class="empty">Nothing was logged on this day.</p>')

    for r in view["repos"]:
        parts = [f'<section class="card repo"><h3>{esc(r["name"])} <small>{esc(r["entry"])}</small></h3>']
        for t in r["threads"]:
            st = t["status"].lower()
            steps = f'<span class="steps">steps {t["steps_done"]}/{t["steps_total"]}</span>' if t["steps_total"] else ""
            parts.append(f'<div class="thread"><div class="thread-head"><span class="t">{esc(t["title"])}</span>'
                         f'<span class="status {esc(st)}">{esc(t["status"])}</span>{steps}<code>{esc(t["slug"])}</code></div>')
            for e in t["entries"]:
                bullets = "".join(f"<li>{inline_md(b)}</li>" for b in e["bullets"]) or "<li class=\"empty\">(no notes)</li>"
                extra = f' <span class="extra">{inline_md(e["extra"])}</span>' if e["extra"] else ""
                when = e["time"] or "—"
                parts.append(f'<div class="entry"><div class="when">{esc(when)}</div><div>'
                             f'{chip("agent", e["agent"])}{chip("machine", e["machine"])}{extra}<ul>{bullets}</ul></div></div>')
            for dcs in t["decisions"]:
                parts.append(f'<p class="decision"><b>Decision</b> · {inline_md(dcs["text"])}</p>')
            nxt = t["current"].get("next action")
            blk = t["current"].get("blockers")
            if nxt:
                parts.append(f'<p class="next"><b>Next:</b> {inline_md(nxt)}</p>')
            if blk and blk.lower() not in ("none", "-", ""):
                parts.append(f'<p class="next"><b>Blocked:</b> {inline_md(blk)}</p>')
            parts.append("</div>")
        parts.append("</section>")
        body.append("".join(parts))

    if cfg.get("timeline", True) and view["timeline"]:
        rows = []
        for x in view["timeline"]:
            what = " · ".join(x["bullets"]) if x["bullets"] else "—"
            if len(what) > 220:
                what = what[:217].rstrip() + "…"
            when = x["time"] or "—"
            rows.append(f'<tr><td class="when">{esc(when)}</td><td>{esc(x["repo"])} / {esc(x["thread"])}</td>'
                        f'<td>{chip("agent", x["agent"])}{chip("machine", x["machine"])}</td><td class="what">{inline_md(what)}</td></tr>')
        body.append('<h2>Timeline</h2><section class="card"><table><tr><th>time</th><th>repo / thread</th><th>who · where</th><th>what</th></tr>'
                    + "".join(rows) + "</table></section>")

    body.append(f'<footer>Built by thread-handoff daily_log.py from the agents\' progress notes · <a href="index.html">index</a></footer>')
    return page(f"{date} · agent daily log", "".join(body))


def first_sentence(md: str) -> str:
    text = re.sub(r"[*`#]", "", md).strip()
    text = text.split("\n", 1)[0]
    m = re.match(r"(.+?[.!?])(\s|$)", text)
    return (m.group(1) if m else text)[:220]


def render_index(repos: list[dict], d: Path, cfg: dict, dates: list[str]) -> str:
    owner = cfg.get("owner") or ""
    body = [f'<header><h1>{esc(owner + " — " if owner else "")}Agent daily log</h1><nav><a href="latest.html">today</a></nav></header>',
            f'<p class="summary">{len(dates)} day{"s" if len(dates) != 1 else ""} with activity · repos: '
            + esc(", ".join(r["name"] for r in repos)) + "</p>"]
    by_month: dict[str, list[str]] = {}
    for date in sorted(dates, reverse=True):
        by_month.setdefault(date[:7], []).append(date)
    body.append('<div class="months">')
    for month, ds in by_month.items():
        try:
            label = dt.date.fromisoformat(month + "-01").strftime("%B %Y")
        except ValueError:
            label = month
        body.append(f"<h2>{esc(label)}</h2><ul class=\"days\">")
        for date in ds:
            v = day_view(repos, date)
            s = v["stats"]
            _, text = read_narrative(narrative_path(d, date))
            preview = first_sentence(text) if text else ", ".join(
                f"{r['name']}: " + "; ".join(t["title"] for t in r["threads"]) for r in v["repos"])
            counts = f"{s['repos']} repo{'s' if s['repos'] != 1 else ''} · {s['threads']} thread{'s' if s['threads'] != 1 else ''} · {s['entries']} entr{'ies' if s['entries'] != 1 else 'y'}"
            body.append(f'<li><div><a href="{date}.html"><b>{esc(pretty_date(date).split(",")[0])}</b> {esc(date)}</a>'
                        f'<div class="counts">{esc(counts)}</div></div><div class="preview">{esc(preview)}</div></li>')
        body.append("</ul>")
    body.append("</div>")
    body.append("<footer>Built by thread-handoff daily_log.py</footer>")
    return page("Agent daily log", "".join(body))


def write_if_changed(path: Path, text: str) -> bool:
    try:
        if path.read_text(encoding="utf-8") == text:
            return False
    except OSError:
        pass
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return True


def render(d: Path, cfg: dict, repos: list[dict], dates_to_render: list[str], quiet: bool = False) -> None:
    dates = all_dates(repos)
    today = dt.date.today().isoformat()
    nav_dates = sorted(set(dates) | {today})
    for date in dates_to_render:
        view = day_view(repos, date)
        i = nav_dates.index(date) if date in nav_dates else None
        prev_d = nav_dates[i - 1] if i is not None and i > 0 else None
        next_d = nav_dates[i + 1] if i is not None and i + 1 < len(nav_dates) else None
        changed = write_if_changed(d / f"{date}.html", render_day(view, prev_d, next_d, read_narrative(narrative_path(d, date)), cfg))
        if not quiet:
            print(f"{date}.html: {'written' if changed else 'unchanged'} ({view['stats'].get('entries', 0)} entries)")
    write_if_changed(d / "index.html", render_index(repos, d, cfg, dates))
    latest = f'<!doctype html><meta charset="utf-8"><meta http-equiv="refresh" content="0; url={today}.html"><a href="{today}.html">today</a>\n'
    write_if_changed(d / "latest.html", latest)


# ====================================================================== commands
def dates_arg(args) -> list[str]:
    if getattr(args, "date", None):
        return [args.date]
    today = dt.date.today()
    return [(today - dt.timedelta(days=1)).isoformat(), today.isoformat()]


def cmd_init(args) -> None:
    d = log_dir(create=True)
    cfg = load_config(d)
    if args.owner:
        cfg["owner"] = args.owner
    if args.narrator:
        cfg["narrator"] = args.narrator
    save_config(d, cfg)
    print(f"daily log folder: {d}")
    print(f"config:           {config_path(d)}")
    print(f"repos:            {cfg['repos'] or '(none yet — run: daily_log.py add-repo /path/to/repo)'}")


def cmd_config(args) -> None:
    d = log_dir()
    cfg = load_config(d)
    print(f"folder:   {d}")
    print(f"dropbox:  {json.dumps({k: str(v) for k, v in dropbox_roots().items()})}")
    print(f"machine:  {machine_name()}")
    print(json.dumps(cfg, indent=2))
    for entry in cfg["repos"]:
        r = resolve_repo(entry)
        print(f"  repo {entry!r:40} -> {r if r else 'NOT FOUND on this machine'}")


def cmd_add_repo(args) -> None:
    start = Path(args.path or ".").expanduser().resolve()
    if ts is not None:
        try:
            store = ts.resolve_store(start)
        except ts.StoreError as exc:
            sys.exit(f"not added: {exc}")
        if store is not None and not store.local_only and store.via != "fallback":   # plain folders are added by path below
            d = log_dir(create=True)
            cfg = load_config(d)
            entry = portable_repo_entry(store.path.parent)
            if entry in cfg["repos"]:
                print(f"already listed: {entry}")
                return
            cfg["repos"].append(entry)
            save_config(d, cfg)
            print(f"added {entry} -> {config_path(d)}")
            return
    root = main_worktree_root(start)
    if local_only_repo(start) or local_only_repo(root):
        print(f"not added: {start} has local-only thread history")
        return
    d = log_dir(create=True)
    cfg = load_config(d)
    entry = portable_repo_entry(root)
    if entry in cfg["repos"] or str(root) in cfg["repos"]:
        print(f"already listed: {entry}")
        return
    cfg["repos"].append(entry)
    save_config(d, cfg)
    print(f"added {entry} -> {config_path(d)}")


def cmd_json(args) -> None:
    d = log_dir()
    cfg = load_config(d)
    repos, missing = collect(cfg)
    date = args.date or dt.date.today().isoformat()
    view = day_view(repos, date)
    view["missing_repos"] = missing
    print(json.dumps(view, indent=2, ensure_ascii=False))


def cmd_render(args) -> None:
    d = log_dir(create=True)
    cfg = load_config(d)
    repos, missing = collect(cfg)
    for m in missing:
        print(f"warning: repo not found on this machine: {m}", file=sys.stderr)
    dates = all_dates(repos) if args.all else dates_arg(args)
    render(d, cfg, repos, dates)


def cmd_narrate(args) -> None:
    d = log_dir(create=True)
    cfg = load_config(d)
    if args.narrator:
        cfg["narrator"] = args.narrator
    repos, _ = collect(cfg)
    date = args.date or dt.date.today().isoformat()
    view = day_view(repos, date)
    if not view["repos"]:
        print(f"{date}: nothing logged, no narrative to write")
    elif narrate(d, cfg, view, force=args.force):
        print(f"{date}: narrative written by {cfg['narrator']} -> {narrative_path(d, date)}")
    else:
        print(f"{date}: narrative up to date (or narrator unavailable — see stderr)")
    render(d, cfg, repos, [date], quiet=True)


def cmd_tick(args) -> None:
    d = log_dir(create=True)
    cfg = load_config(d)
    me = machine_name()
    if cfg.get("orchestrator_machine") and cfg["orchestrator_machine"] != me and not args.force:
        return  # another machine owns the schedule; stay silent
    repos, _ = collect(cfg)
    today = dt.date.today()
    yesterday = (today - dt.timedelta(days=1)).isoformat()
    render(d, cfg, repos, [yesterday, today.isoformat()], quiet=True)
    now = dt.datetime.now()
    wrote = False
    if now.hour >= int(cfg.get("narrate_hour", 22)):
        wrote |= narrate(d, cfg, day_view(repos, today.isoformat()))
    # catch up on yesterday if the machine was off at narrate time
    if not narrative_path(d, yesterday).exists():
        wrote |= narrate(d, cfg, day_view(repos, yesterday))
    if wrote:
        render(d, cfg, repos, [yesterday, today.isoformat()], quiet=True)


def cmd_install_schedule(args) -> None:
    d = log_dir(create=True)
    cfg = load_config(d)
    cfg["orchestrator_machine"] = machine_name()
    save_config(d, cfg)
    script = Path(__file__).resolve()
    python = shutil.which("python3") or sys.executable
    if sys.platform == "darwin":
        plist = Path.home() / "Library" / "LaunchAgents" / f"{LAUNCHD_LABEL}.plist"
        logf = Path.home() / "Library" / "Logs" / "thread-handoff-daily-log.log"
        env_items = f"<key>PATH</key><string>{esc(os.environ.get('PATH', '/usr/bin:/bin'))}</string>"
        if os.environ.get("DAILY_LOG_DIR"):
            env_items += f"<key>DAILY_LOG_DIR</key><string>{esc(os.environ['DAILY_LOG_DIR'])}</string>"
        env_lines = f"<key>EnvironmentVariables</key><dict>{env_items}</dict>"
        content = f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>{LAUNCHD_LABEL}</string>
  <key>ProgramArguments</key><array><string>{esc(python)}</string><string>{esc(str(script))}</string><string>tick</string></array>
  <key>StartInterval</key><integer>3600</integer>
  <key>RunAtLoad</key><true/>
  <key>StandardOutPath</key><string>{esc(str(logf))}</string>
  <key>StandardErrorPath</key><string>{esc(str(logf))}</string>
  {env_lines}
</dict></plist>
"""
        plist.parent.mkdir(parents=True, exist_ok=True)
        plist.write_text(content, encoding="utf-8")
        uid = os.getuid()
        subprocess.run(["launchctl", "bootout", f"gui/{uid}", str(plist)], capture_output=True)
        res = subprocess.run(["launchctl", "bootstrap", f"gui/{uid}", str(plist)], capture_output=True, text=True)
        if res.returncode != 0:
            res = subprocess.run(["launchctl", "load", "-w", str(plist)], capture_output=True, text=True)
        print(f"launchd job installed: {plist}")
        print(f"  runs `daily_log.py tick` hourly (and at login); log: {logf}")
        print(f"  this machine ({machine_name()}) is now the orchestrator; other machines' ticks stay quiet")
        if res.returncode != 0:
            print(f"  launchctl said: {res.stderr.strip()} — try: launchctl bootstrap gui/{uid} {plist}")
    else:
        line = f"7 * * * * {python} {script} tick >> $HOME/.cache/thread-handoff/daily-log.log 2>&1"
        print("Not macOS — add this line with `crontab -e`:")
        print("  " + line)
        print(f"this machine ({machine_name()}) is recorded as the orchestrator in {config_path(d)}")


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="daily_log.py", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("init", help="create the daily-log folder and config.json")
    s.add_argument("--owner", help="your name, used in headings and the narrator prompt")
    s.add_argument("--narrator", choices=["claude", "codex", "none"])
    s.set_defaults(fn=cmd_init)

    s = sub.add_parser("config", help="show resolved paths and config"); s.set_defaults(fn=cmd_config)

    s = sub.add_parser("add-repo", help="add a repo to config.json (default: current directory's repo)")
    s.add_argument("path", nargs="?"); s.set_defaults(fn=cmd_add_repo)

    s = sub.add_parser("json", help="print the aggregated day as JSON")
    s.add_argument("--date"); s.set_defaults(fn=cmd_json)

    s = sub.add_parser("render", help="render day pages and index")
    s.add_argument("--date"); s.add_argument("--all", action="store_true", help="every day that has entries")
    s.set_defaults(fn=cmd_render)

    s = sub.add_parser("narrate", help="write the narrative with the configured narrator, then render")
    s.add_argument("--date"); s.add_argument("--force", action="store_true"); s.add_argument("--narrator", choices=["claude", "codex", "none"])
    s.set_defaults(fn=cmd_narrate)

    s = sub.add_parser("tick", help="hourly scheduler entry point")
    s.add_argument("--force", action="store_true", help="run even if another machine is the orchestrator")
    s.set_defaults(fn=cmd_tick)

    s = sub.add_parser("install-schedule", help="install the hourly launchd job on this machine"); s.set_defaults(fn=cmd_install_schedule)

    args = p.parse_args(argv)
    args.fn(args)


if __name__ == "__main__":
    main()
