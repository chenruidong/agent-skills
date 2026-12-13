#!/usr/bin/env python3
"""Pull this Mac's apps that are behind origin/main, then update the ones that need it.

    updateapps.py status  [ID ...] [--no-fetch] [--json]    what is behind, what would happen (fetches)
    updateapps.py update  [ID ...] [--dry-run] [--no-restart] [--ignore-hints]
    updateapps.py pull    ID [--ignore-hints]                fast-forward one app's checkout
    updateapps.py needs   ID [--json]                        does its running process need an update?
    updateapps.py restart ID                                 kickstart its LaunchAgent, then check it
    updateapps.py schedule install|uninstall|status [--hour 2 --minute 0]   the daily `update` LaunchAgent
    updateapps.py last                                       the latest run that schedule logged

The apps are the registered apps of this Mac's apps-dashboard (`appsd.py scan --json`).  A checkout is
fast-forwarded only through code_sync.py (`work-start --update`, then `release`), never a bare pull, and
only when it is clean, on its default branch, tracking origin/<that branch>, behind and not ahead, not owned
by another task, not in use by another process, and not an iCloud/personal repository.  Nothing is
switched, stashed, reset or started.  An app whose process also runs code from other checkouts declares them
in its checkout's .update-apps.json (see `watched`); their changes since the process started count towards
its restart, though those checkouts are not fetched or pulled here.  Python 3.8+, standard library only.

Exit: 0 ok, 1 a step failed, 2 usage, 3 the dashboard is not installed on this Mac.
Test hooks: UPDATE_APPS_SCAN=<saved scan --json>, UPDATE_APPS_NO_RESTART_EXEC=1 (print, do not kickstart).
"""
import argparse
import calendar
import concurrent.futures
import datetime
import fnmatch
import json
import os
import plistlib
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve()
SKILLS = [HERE.parents[2], Path("~/.agents/skills").expanduser()]
ENV = dict(os.environ, GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="Never")
ENV.setdefault("GIT_SSH_COMMAND", "ssh -o BatchMode=yes -o ConnectTimeout=10")

DOC_DIRS = {"docs", "doc", "tests", "test", "__tests__", ".github", ".threads"}
DOC_NAMES = {"LICENSE", "LICENSE.txt", ".gitignore", ".gitattributes", ".editorconfig", "CODEOWNERS",
             ".update-apps.json"}  # the declaration below: not code the process runs
DEP_NAMES = {"pyproject.toml", "setup.py", "setup.cfg", "Pipfile", "Pipfile.lock", "poetry.lock", "uv.lock",
             "environment.yml", "environment.yaml", "package.json", "package-lock.json", "npm-shrinkwrap.json",
             "yarn.lock", "pnpm-lock.yaml", "bun.lockb", "Gemfile", "Gemfile.lock", "Cargo.toml", "Cargo.lock",
             "go.mod", "go.sum"}
HINT = re.compile(r"\b(restart(s|ed|ing)?|reload|update[sd]?|updating|deploy(s|ed|ing|ment)?|rebuild|reinstall|"
                  r"install(ation)?|launchctl|kickstart|npm (ci|install)|pip install)\b", re.I)
NO_ORIGIN = "no remote named origin"
QUIET = ("current", "not-running", "none")  # needs-verdicts with nothing to do or report
MANUAL = ("deps", "deploy", "manual-restart")  # verdicts that need a human step, so docs hints are shown


class Fatal(Exception):
    def __init__(self, message, code=1):
        super().__init__(message)
        self.code = code


def say(text=""):
    print(text, flush=True)


def plural(n, word):
    return "%d %s%s" % (n, word, "" if n == 1 else "s")


# ------------------------------------------------------------------ plumbing

def run(cmd, cwd=None, timeout=60):
    try:
        done = subprocess.run([str(c) for c in cmd], cwd=cwd, env=ENV, stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True,
                              timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 124, "", str(exc)
    return done.returncode, done.stdout, done.stderr


def git(root, *args, timeout=60):
    return run(["git", "-C", root] + list(args), timeout=timeout)


def sibling(skill, script, env):
    if os.environ.get(env):
        return Path(os.environ[env]).expanduser()
    for base in SKILLS:
        path = base / skill / "scripts" / script
        if path.is_file():
            return path
    raise Fatal("cannot find %s/scripts/%s (is the skill installed?)" % (skill, script))


def appsd():
    return sibling("apps-dashboard", "appsd.py", "APPSD")


def code_sync():
    return sibling("thread-handoff", "code_sync.py", "CODE_SYNC")


def scan_apps():
    """Every app the dashboard sees on this Mac."""
    saved = os.environ.get("UPDATE_APPS_SCAN")
    if saved:
        return json.loads(Path(saved).read_text())["apps"]
    code, out, err = run([sys.executable, appsd(), "scan", "--json"], timeout=120)
    if code == 3:
        raise Fatal("the apps dashboard is not installed on this Mac (appsd exit 3); this skill needs its registry", 3)
    if code != 0:
        raise Fatal("`appsd scan --json` failed: %s" % ((err or out).strip()[-300:] or code))
    return json.loads(out)["apps"]


def pick(apps, ids):
    """The apps to work on: the named ones, else every registered app (unregistered listeners are not ours)."""
    registered = {a["id"]: a for a in apps if a.get("registered")}
    if not ids:
        return list(registered.values())
    missing = [i for i in ids if i not in registered]
    if missing:
        raise Fatal("not a registered app on this Mac: %s (registered: %s; `appsd register` brings one in)"
                    % (", ".join(missing), ", ".join(registered)), 2)
    return [registered[i] for i in ids]


def inside(path, root):
    return bool(path) and (path == root or path.startswith(root.rstrip("/") + "/"))


def code_in_root(command, root):
    """Does the command run a script, or an interpreter, that lives in the checkout?  A data or reports
    directory argument that happens to sit inside the checkout does not count."""
    base = re.escape(root.rstrip("/"))
    return bool(re.search(base + r"/\S*\.(py|mjs|cjs|js|ts|sh|rb)\b|" + base + r"/\S*bin/(python[\d.]*|node|ruby)\b", command))


def epoch(stamp):
    """Seconds for the scan's UTC stamp 'YYYY-MM-DDTHH:MM:SSZ'."""
    return calendar.timegm(time.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ"))


# ------------------------------------------------------------------ git facts

def inspect(path):
    """code_sync's snapshot of the checkout holding `path`, or (None, why)."""
    code, out, err = run([sys.executable, code_sync(), "inspect", "--repo", path])
    try:
        data = json.loads(out)
    except ValueError:
        return None, (err or out).strip()[-300:] or "inspect failed"
    if data.get("state") == "refused":
        return None, data.get("error", "refused")
    return data, None


def default_branch(root):
    code, out, _ = git(root, "symbolic-ref", "--short", "refs/remotes/origin/HEAD")
    if code == 0 and out.strip().startswith("origin/"):
        return out.strip()[len("origin/"):]
    for name in ("main", "master"):
        if git(root, "show-ref", "--verify", "--quiet", "refs/remotes/origin/" + name)[0] == 0:
            return name
    return None


def fetch(root):
    """The fetch code_sync does (no prune, no tags, no prompts).  None on success, else the error."""
    if "origin" not in git(root, "remote")[1].split():
        return NO_ORIGIN
    args = ["-c", "fetch.prune=false", "fetch", "--no-tags", "origin", "+refs/heads/*:refs/remotes/origin/*"]
    out = err = ""
    for attempt in (1, 2):
        code, out, err = git(root, *args, timeout=90)
        if code == 0:
            return None
        if attempt == 1 and "cannot lock ref" in err:
            time.sleep(2)  # the background fetch holds a ref lock: once more
            continue
        break
    lines = (err or out).strip().splitlines()
    return lines[-1][:300] if lines else "fetch failed"


def process_tree():
    parent, kids = {}, {}
    for line in run(["ps", "-axo", "pid=,ppid="])[1].splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
            parent[int(parts[0])] = int(parts[1])
            kids.setdefault(int(parts[1]), []).append(int(parts[0]))
    return parent, kids


def exempt_pids(apps):
    """Pids that are not 'someone working in the checkout': this run, its ancestors (the agent session and
    its shell) and descendants, and every app's own server with its children."""
    parent, kids = process_tree()
    seen = set()
    pid = os.getpid()
    while pid and pid not in seen:
        seen.add(pid)
        pid = parent.get(pid, 0)
    stack = [os.getpid()]
    for app in apps:
        for value in ((app.get("process") or {}).get("pid"), (app.get("launchd") or {}).get("pid")):
            if value:
                seen.add(int(value))
                stack.append(int(value))
    while stack:
        for child in kids.get(stack.pop(), []):
            if child not in seen:
                seen.add(child)
                stack.append(child)
    return seen


def busy_with(facts, exempt):
    rows = []
    for row in (facts.get("availability") or {}).get("processes") or []:
        if str(row.get("pid", "")).isdigit() and int(row["pid"]) in exempt:
            continue
        rows.append("%s (pid %s)" % (row.get("command", "?"), row.get("pid")))
    return rows


# ------------------------------------------------------------------ verdicts (pure)

def recent_minutes():
    """An app that (re)started more recently than this is probably being deployed by someone right now."""
    try:
        return float(os.environ.get("UPDATE_APPS_RECENT_MINUTES", "10"))
    except ValueError:
        return 10.0


def started_ago(app, ignore=False):
    """Minutes since the app's process started, if that is within recent_minutes() (and not ignored)."""
    started = (app.get("process") or {}).get("started")
    if ignore or not started:
        return None
    ago = (time.time() - epoch(started)) / 60.0
    return ago if ago < recent_minutes() else None


def decide_pull(facts, default, busy, recent=None):
    """(action, reason).  action: current | pull | skip.  `recent`: minutes since the app (re)started, if recent."""
    if facts.get("local_only"):
        return "skip", "iCloud/personal checkout: local Git only by policy (no fetch, no pull); update it by hand"
    if facts.get("cluster"):
        return "skip", "HPC cluster checkout: use the cluster-jobs workflow"
    if not default:
        return "skip", "no origin remote with a main or master branch to compare with"
    branch, upstream = facts.get("branch"), facts.get("upstream")
    if branch != default:
        return "skip", "on %s, not %s: not switched" % (branch, default)
    if upstream != "origin/" + default:
        return "skip", "tracks %s, expected origin/%s" % (upstream or "nothing", default)
    ahead, behind = facts.get("ahead") or 0, facts.get("behind") or 0
    changes = facts.get("changes") or []
    if not behind:
        note = " (%s uncommitted)" % len(changes) if changes else ""
        return "current", ("ahead of origin/%s by %d, nothing to pull" % (default, ahead) if ahead else "up to date") + note
    if ahead:
        return "skip", "diverged: %d ahead, %d behind" % (ahead, behind)
    if changes:
        return "skip", "%d behind, but %s: left alone" % (behind, plural(len(changes), "uncommitted file"))
    if facts.get("owner"):
        return "skip", "%d behind, but owned by %s (work in progress)" % (behind, facts["owner"].get("owner"))
    if busy:
        return "skip", "%d behind, but in use by %s (--ignore-hints to pull anyway)" % (behind, ", ".join(busy[:3]))
    if recent is not None:
        return "skip", ("%d behind, but the app (re)started %d min ago: someone may be deploying it; "
                        "try later, or --ignore-hints" % (behind, recent))
    return "pull", "%d behind: fast-forward" % behind


def classify_files(paths):
    docs, deps, code = [], [], []
    for path in paths:
        parts = path.split("/")
        base = parts[-1]
        if base in DEP_NAMES or fnmatch.fnmatch(base, "requirements*.txt"):
            deps.append(path)
        elif (base in DOC_NAMES or base.lower().startswith("readme") or base.endswith((".md", ".rst"))
              or any(p in DOC_DIRS for p in parts[:-1])):
            docs.append(path)
        else:
            code.append(path)
    return docs, deps, code


def decide_needs(info):
    """(verdict, reason) for an app.  info: running, same, unknown_base, runs_from, cwd, label, dirty,
    docs / deps / code (changed files since the process started), and optionally watched (changed files of
    other checkouts it also runs, as 'checkout/path') and watched_dirty (their uncommitted edits since then)."""
    if not info["running"]:
        return "not-running", "not running; it loads the new code whenever it next starts"
    watched = info.get("watched") or []
    if info["same"] and not watched:
        return "current", "running the code that is checked out"
    n_changed = len(info["code"]) + len(info["deps"])
    if not n_changed and not watched and not info["unknown_base"]:
        return "none", "only docs/tests changed since it started (%s)" % plural(len(info["docs"]), "file")
    parts = []
    if info["unknown_base"] and not info["same"]:
        parts.append("it started before the checked-out code (cannot tell which files changed)")
    elif n_changed:
        parts.append("%s changed since it started" % plural(n_changed, "code/dependency file"))
    if watched:
        names = sorted(set(w.split("/", 1)[0] for w in watched))
        parts.append("%s of %s, which it also runs, changed since it started (%s%s)" % (
            plural(len(watched), "file"), " and ".join(names), ", ".join(watched[:3]),
            ", …" if len(watched) > 3 else ""))
    changed = "; ".join(parts)
    if not info["runs_from"]:
        return "deploy", ("runs a copy (%s), not the checkout: %s; a copy changes only through the app's own "
                          "deploy step" % (info["cwd"] or "unknown", changed))
    if info["dirty"]:
        return "hold", "%s, but the checkout has %s: a restart would run them; left alone" % (
            changed, plural(info["dirty"], "uncommitted file"))
    if info.get("watched_dirty"):
        return "hold", ("%s, but code it also runs has %s edited since it started and not committed: a restart "
                        "would run them; left alone" % (changed, plural(info["watched_dirty"], "file")))
    if not info["label"]:
        return "manual-restart", "%s, and no loaded LaunchAgent starts it: restart it where it was started" % changed
    if info.get("recent") is not None:
        return "wait", "%s, but it (re)started %d min ago: someone may be deploying it; try later, or --ignore-hints" % (
            changed, info["recent"])
    if info["deps"]:
        return "deps", "%s, including dependency files (%s): install per the app's docs, then restart" % (
            changed, ", ".join(info["deps"][:4]))
    return "restart", "%s: restart its LaunchAgent" % changed


# ------------------------------------------------------------------ the running code

def commit_at(root, started):
    """The commit the checkout was on when the process started: the reflog, else by commit time."""
    spec = "HEAD@{%s +0000}" % started.replace("T", " ").rstrip("Z")
    code, out, err = git(root, "rev-parse", "--verify", spec)
    if code == 0 and out.strip() and "only goes back" not in err:
        return out.strip()
    return git(root, "rev-list", "-n1", "--before=" + started, "HEAD")[1].strip() or None


WATCH_FILE = ".update-apps.json"


def watched(root):
    """Other checkouts whose code the app's process also runs, as the app's own checkout declares them in
    .update-apps.json:  {"also_runs": [{"repo": "../other", "paths": ["pkg/*.py"]}]}.  `repo` is the other
    checkout, relative to the app's (or absolute, or ~/...), or a list of candidates of which the first that is
    a checkout on this Mac counts; `paths` are fnmatch patterns relative to it, where `*` also crosses `/`.  Returns (entries, notes): entries {"name", "repo", "paths"} for checkouts present on
    this Mac, notes for what is declared but cannot be used.  Never raises: a bad declaration in one app must
    not stop a run for every app."""
    try:
        text = (Path(root) / WATCH_FILE).read_text()
    except FileNotFoundError:
        return [], []
    except OSError as exc:
        return [], ["%s unreadable (%s): other checkouts are not watched" % (WATCH_FILE, exc)]
    try:
        rows = json.loads(text).get("also_runs") or []
        if not isinstance(rows, list):
            raise ValueError
    except (ValueError, AttributeError):
        return [], ['%s is not {"also_runs": [...]}: other checkouts are not watched' % WATCH_FILE]
    entries, notes = [], []
    for row in rows:
        repos = row.get("repo") if isinstance(row, dict) else None
        repos = [repos] if isinstance(repos, str) else repos
        paths = row.get("paths") if isinstance(row, dict) else None
        if (not isinstance(repos, list) or not repos or not all(isinstance(r, str) and r for r in repos)
                or not isinstance(paths, list) or not paths or not all(isinstance(p, str) and p for p in paths)):
            notes.append('%s: %s needs "repo" and a list of "paths"' % (WATCH_FILE, json.dumps(row)[:80]))
            continue
        tried = []
        for declared in repos:
            where = Path(os.path.expanduser(declared))
            where = os.path.realpath(str(where if where.is_absolute() else Path(root) / where))
            top = git(where, "rev-parse", "--show-toplevel")[1].strip() if os.path.isdir(where) else ""
            if top and os.path.realpath(top) == where:
                entries.append({"name": os.path.basename(where), "repo": where, "paths": list(paths)})
                break
            tried.append("%s (%s)" % (declared, where))
        else:
            one = len(tried) == 1
            notes.append("%s: %s %s on this Mac: %s not watched" % (
                WATCH_FILE, " or ".join(tried), "is not a git checkout" if one else "are not git checkouts",
                "its changes are" if one else "their changes are"))
    return entries, notes


def porcelain_paths(out):
    """Paths in `git status --porcelain -z` output (a rename's or copy's source entry is skipped)."""
    fields, paths, skip = out.split("\0"), [], False
    for field in fields:
        if skip:
            skip = False
            continue
        if len(field) > 3:
            paths.append(field[3:])
            skip = field[0] in "RC"
    return paths


def watched_changes(entry, started):
    """(changed, dirty, note) for one watched checkout: its files matching the declared patterns that changed
    since the process started.  Committed changes come from the commit it was on then (as for the app's own
    checkout); an uncommitted file counts when it was edited (or deleted) after the start, since the process
    already runs one edited before.  `dirty` lists those uncommitted ones."""
    repo = entry["repo"]

    def match(path):
        return any(fnmatch.fnmatchcase(path, pattern) for pattern in entry["paths"])

    changed, dirty, note = [], [], None
    base = commit_at(repo, started)
    if base is None:
        note = "%s: no commit from before the process started; cannot tell what changed there" % entry["name"]
    else:
        out = git(repo, "diff", "--name-only", "--no-renames", "-z", base, "HEAD")[1]
        changed = [n for n in out.split("\0") if n and match(n)]
    code, out, err = git(repo, "status", "--porcelain", "-z", "--untracked-files=all")
    if code != 0:
        note = "%s: git status failed (%s)" % (entry["name"], (err or out).strip()[-120:])
    for path in porcelain_paths(out if code == 0 else ""):
        if not match(path):
            continue
        try:
            edited = os.stat(os.path.join(repo, path)).st_mtime > epoch(started)
        except OSError:
            edited = True  # deleted: when is unknown, so count it
        if edited:
            dirty.append(path)
            if path not in changed:
                changed.append(path)
    return changed, dirty, note


def analyse(app, facts, target="HEAD", ignore_recent=False):
    """What the running process lacks of `target` (HEAD; origin/<branch> to predict a pull), including the
    other checkouts the app's .update-apps.json says it also runs (their HEAD as it is now)."""
    root = facts["repo"]
    process, launchd = app.get("process") or {}, app.get("launchd") or {}
    cwd = os.path.expanduser(process.get("cwd") or "")
    text = " ".join([process.get("command") or "", launchd.get("program") or ""])
    info = {"running": bool(process.get("pid")), "cwd": process.get("cwd") or "", "docs": [], "deps": [],
            "code": [], "same": False, "unknown_base": False, "dirty": len(facts.get("changes") or []),
            "recent": started_ago(app, ignore_recent),
            "runs_from": inside(cwd, root) or code_in_root(text, root),
            "label": launchd.get("label") if launchd.get("loaded") and not launchd.get("disabled") else None,
            "watched": [], "watched_dirty": 0, "notes": []}
    if not info["running"]:
        return info
    if process.get("started"):
        entries, info["notes"] = watched(root)
        for entry in entries:
            changed, dirty, note = watched_changes(entry, process["started"])
            info["watched"].extend("%s/%s" % (entry["name"], path) for path in sorted(changed))
            info["watched_dirty"] += len(dirty)
            if note:
                info["notes"].append(note)
    started = process.get("started")
    base = commit_at(root, started) if started else None
    head = git(root, "rev-parse", target)[1].strip()
    if base is None:
        info["unknown_base"] = True
        committed = git(root, "log", "-1", "--format=%ct", target)[1].strip()
        info["same"] = bool(started and committed.isdigit() and int(committed) <= epoch(started))
    elif base == head:
        info["same"] = True
    else:
        names = [n for n in git(root, "diff", "--name-only", "--no-renames", "-z", base, head)[1].split("\0") if n]
        info["docs"], info["deps"], info["code"] = classify_files(names)
    return info


def doc_hints(root, limit=6):
    """Lines of the repo's own docs that talk about updating, deploying or restarting."""
    rows = []
    for name in ("AGENTS.md", "CLAUDE.md", "README.md"):
        try:
            lines = (Path(root) / name).read_text(errors="replace").splitlines()
        except OSError:
            continue
        taken = 0
        for number, line in enumerate(lines, 1):
            if line.startswith(("@", "{", '"')) or not HINT.search(line) or len(line) > 400:
                continue
            rows.append("%s:%d: %s" % (name, number, line.strip()[:150]))
            taken += 1
            if taken == 3 or len(rows) >= limit:
                break
    return rows[:limit]


# ------------------------------------------------------------------ survey

def survey(apps, do_fetch=True, ignore_hints=False, everyone=None):
    """One record per app; each distinct repository is fetched once, in parallel."""
    records, by_repo = [], {}
    for app in apps:
        codebase = app.get("codebase") or {}
        record = {"id": app["id"], "app": app, "facts": None, "default": None, "action": "skip", "reason": "",
                  "fetch_error": None}
        records.append(record)
        if not codebase.get("path"):
            record["reason"] = "no codebase registered"
        elif not codebase.get("git"):
            record["reason"] = "not a git checkout"
    todo = [r for r in records if not r["reason"]]
    errors = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        for record, (facts, why) in zip(todo, pool.map(lambda r: inspect(r["app"]["codebase"]["path"]), todo)):
            if facts is None:
                record["reason"] = "cannot inspect: %s" % why
                continue
            record["facts"] = facts
            if not (facts.get("local_only") or facts.get("cluster")):
                by_repo.setdefault(facts["repo"], []).append(record)
        if do_fetch and by_repo:
            roots = list(by_repo)
            errors = dict(zip(roots, pool.map(fetch, roots)))
            fetched = [r for rows in by_repo.values() for r in rows if not errors[r["facts"]["repo"]]]
            for record, (facts, _) in zip(fetched, pool.map(lambda r: inspect(r["facts"]["repo"]), fetched)):
                record["facts"] = facts or record["facts"]  # fresh ahead/behind and cwd hints
    exempt = exempt_pids(everyone or apps)
    for record in records:
        facts = record["facts"]
        if facts is None:
            continue
        if facts["repo"] in by_repo:
            record["fetch_error"] = errors.get(facts["repo"])
            record["default"] = default_branch(facts["repo"])
        if record["fetch_error"]:
            record["reason"] = ("no origin remote: nothing to compare with" if record["fetch_error"] == NO_ORIGIN
                                else "fetch failed: %s" % record["fetch_error"])
            continue
        busy = [] if ignore_hints else busy_with(facts, exempt)
        record["ignore_hints"] = ignore_hints
        record["action"], record["reason"] = decide_pull(facts, record["default"], busy,
                                                         started_ago(record["app"], ignore_hints))
    return records


def predicted(record):
    """The needs-verdict, as it will be after the pull (or now, if nothing is pulled)."""
    facts = record["facts"]
    if facts is None:
        return None
    pulling = record["action"] == "pull" and record["default"]
    info = analyse(record["app"], facts, "origin/" + record["default"] if pulling else "HEAD",
                   record.get("ignore_hints", False))
    if pulling:
        info["dirty"] = 0
    verdict, reason = decide_needs(info)
    return {"verdict": verdict, "reason": reason, "deps": info["deps"], "code": len(info["code"]),
            "docs": len(info["docs"]), "watched": info["watched"], "notes": info["notes"]}


def print_notes(app_id, notes, indent="  "):
    """What an app's .update-apps.json declares but this run cannot use: shown whatever the verdict."""
    for note in notes or []:
        say("%s%s: note: %s" % (indent, app_id, note))


def print_needs(app_id, verdict, reason, root):
    say("  %s: %s: %s" % (app_id, verdict, reason))
    if verdict in MANUAL:
        for line in doc_hints(root):
            say("      docs  " + line)


# ------------------------------------------------------------------ actions

def new_owner():
    return "update-apps-%s-%d" % (os.environ.get("HOST_TAG") or "host", os.getpid())


LOCK_BUSY = "Another sync operation is running"


def code_sync_call(args, timeout=180, tries=4, pause=5):
    """Run a code_sync command and return (exit code, its JSON answer).  Its operation lock is also taken by
    the 10-minute background fetch, so a busy lock is waited out and retried (an unattended run must not
    fail, or leave a lease behind, because the two met)."""
    for attempt in range(tries):
        code, out, err = run([sys.executable, code_sync()] + args, timeout=timeout)
        try:
            result = json.loads(out)
        except ValueError:
            result = {"state": "refused", "error": (err or out).strip()[-300:] or "no answer"}
        if code != 0 and LOCK_BUSY in str(result.get("error", "")) and attempt < tries - 1:
            time.sleep(pause)
            continue
        return code, result
    return code, result


def pull_one(record, owner):
    """Fast-forward one surveyed checkout through code_sync.  Returns (ok, message, old head, new head)."""
    facts = record["facts"]
    root, branch, old = facts["repo"], record["default"], facts["head"]
    code, result = code_sync_call(["work-start", "--repo", root, "--branch", branch, "--owner", owner,
                                   "--available", "--update"])
    if code != 0:
        return False, "code_sync refused: %s" % result.get("error", result.get("state")), old, old
    new = result.get("head") or old
    # work-start leaves its lease behind whenever it returns normally; give it back.
    rcode, rresult = code_sync_call(["release", "--repo", root, "--owner", owner], tries=6)
    released = "" if rcode == 0 else (
        " (could not release the code_sync lease: %s; run `python3 %s release --repo %s --owner %s`)"
        % (str(rresult.get("error", ""))[-120:], code_sync(), root, owner))
    state = result.get("state")
    if state == "updated":
        return rcode == 0, "fast-forwarded" + released, old, new
    if state == "current":
        return rcode == 0, "already up to date" + released, old, new
    return False, "code_sync did not update (state %s)%s" % (state, released), old, new


def show_pull(app_id, root, old, new):
    count = int(git(root, "rev-list", "--count", "%s..%s" % (old, new))[1].strip() or 0)
    say("  %s: %s..%s, %s" % (app_id, old[:7], new[:7], plural(count, "commit")))
    for line in git(root, "log", "--format=%h %s", "-n", "8", "%s..%s" % (old, new))[1].splitlines():
        say("      " + line[:110])
    if count > 8:
        say("      … %d more" % (count - 8))


def check_app(app_id, wait=20):
    code, out, err = run([sys.executable, appsd(), "check", app_id, "--wait", str(wait)], timeout=wait + 60)
    for line in (out + err).strip().splitlines():
        say("      " + line)
    return code == 0


def restart_app(app):
    launchd = app.get("launchd") or {}
    if not launchd.get("label") or not launchd.get("loaded"):
        return False, "no loaded LaunchAgent"
    target = "gui/%d/%s" % (os.getuid(), launchd["label"])
    if os.environ.get("UPDATE_APPS_NO_RESTART_EXEC"):
        say("      would run: launchctl kickstart -k " + target)
        return True, "restart skipped (test hook)"
    code, out, err = run(["launchctl", "kickstart", "-k", target])
    if code != 0:
        return False, "launchctl kickstart failed: %s" % ((err or out).strip()[-200:] or code)
    if not check_app(app["id"]):
        return False, "restarted, but the dashboard check is not green (see above)"
    return True, "restarted and up"


# ------------------------------------------------------------------ commands

def cmd_status(args):
    started = time.time()
    apps = scan_apps()
    records = survey(pick(apps, args.ids), do_fetch=not args.no_fetch, everyone=apps)
    for record in records:
        record["needs"] = predicted(record)
    if args.json:
        rows = []
        for r in records:
            facts = r["facts"] or {}
            rows.append({"id": r["id"], "action": r["action"], "reason": r["reason"], "default": r["default"],
                         "repo": facts.get("repo"), "branch": facts.get("branch"), "behind": facts.get("behind"),
                         "ahead": facts.get("ahead"), "needs": r["needs"]})
        say(json.dumps(rows, indent=2))
        return 0
    width = max([len(r["id"]) for r in records] + [4])
    say("%s%s" % (plural(len(records), "app"), "" if args.no_fetch else ", fetched in %.1f s" % (time.time() - started)))
    for r in records:
        say("%-*s  %-7s %s" % (width, r["id"], r["action"], r["reason"]))
        needs = r["needs"]
        if needs and needs["verdict"] not in QUIET:
            say("%-*s  %-7s %s%s" % (width, "", "-> " + needs["verdict"],
                                    "after the pull: " if r["action"] == "pull" else "", needs["reason"]))
        for note in (needs or {}).get("notes") or []:
            say("%-*s  %-7s %s" % (width, "", "note", note))
    return 0


def cmd_pull(args):
    apps = scan_apps()
    record = survey(pick(apps, [args.id]), ignore_hints=args.ignore_hints, everyone=apps)[0]
    say("%s: %s" % (record["id"], record["reason"]))
    if record["action"] != "pull":
        return 0 if record["action"] == "current" else 1
    ok, message, old, new = pull_one(record, new_owner())
    say("%s: %s" % (record["id"], message))
    if ok and old != new:
        show_pull(record["id"], record["facts"]["repo"], old, new)
    return 0 if ok else 1


def cmd_needs(args):
    apps = scan_apps()
    record = survey(pick(apps, [args.id]), do_fetch=False, everyone=apps)[0]
    if record["facts"] is None:
        say("%s: %s" % (record["id"], record["reason"]))
        return 1
    info = analyse(record["app"], record["facts"])
    verdict, reason = decide_needs(info)
    if args.json:
        say(json.dumps({"id": record["id"], "verdict": verdict, "reason": reason, "deps": info["deps"],
                        "code": info["code"], "docs": info["docs"], "watched": info["watched"],
                        "notes": info["notes"]}, indent=2))
        return 0
    print_needs(record["id"], verdict, reason, record["facts"]["repo"])
    for path in (info["deps"] + info["code"] + info["watched"])[:12]:
        say("      changed  " + path)
    print_notes(record["id"], info["notes"], "      ")
    return 0


def cmd_restart(args):
    app = pick(scan_apps(), [args.id])[0]
    ok, message = restart_app(app)
    say("%s: %s" % (app["id"], message))
    return 0 if ok else 1


def cmd_update(args):
    """run_update between a header and a footer line, so a log shows when a run began and whether it ended."""
    say("== update-apps %s (%s)" % (time.strftime("%Y-%m-%d %H:%M:%S %z"),
                                    "scheduled" if os.environ.get("UPDATE_APPS_SCHEDULED") else "manual"))
    try:
        code = run_update(args)
    except Fatal as exc:
        say("FAILED:    %s" % exc)
        code = exc.code
    say("== finished %s, exit %d" % (time.strftime("%H:%M:%S"), code))
    return code


def run_update(args):
    apps = scan_apps()
    records = survey(pick(apps, args.ids), ignore_hints=args.ignore_hints, everyone=apps)
    # The dashboard goes last: restarting it drops the page, and a hiccup there must not hold up the rest.
    records.sort(key=lambda r: r["id"] == "apps-dashboard")
    width = max([len(r["id"]) for r in records] + [4])
    say("== checkouts")
    for r in records:
        say("%-*s  %-7s %s" % (width, r["id"], r["action"], r["reason"]))
    # A checkout skipped after an attempted fetch failed is an operational
    # failure, unlike an expected skip such as a source folder with no remote.
    failures = ["%s: %s" % (r["id"], r["reason"]) for r in records
                if r.get("fetch_error") and r["fetch_error"] != NO_ORIGIN]
    if args.dry_run:
        say("\n== dry run: what would follow (nothing is changed)")
        for r in records:
            needs = predicted(r)
            print_notes(r["id"], (needs or {}).get("notes"))
            if needs and needs["verdict"] not in QUIET:
                print_needs(r["id"], needs["verdict"], ("after the pull: " if r["action"] == "pull" else "") + needs["reason"],
                            r["facts"]["repo"])
        for line in failures:
            say("FAILED:    " + line)
        return 1 if failures else 0
    done, manual, pulled = [], [], {}
    say("\n== pull")
    for r in records:
        if r["action"] != "pull":
            continue
        root = r["facts"]["repo"]
        if root in pulled:
            say("  %s: same checkout as %s" % (r["id"], pulled[root]))
            continue
        pulled[root] = r["id"]
        ok, message, old, new = pull_one(r, new_owner())
        if ok:
            done.append("%s: %s" % (r["id"], message))
            if old != new:
                show_pull(r["id"], root, old, new)
        else:
            say("  %s: %s" % (r["id"], message))
            failures.append("%s: %s" % (r["id"], message))
    if not pulled:
        say("  nothing to pull")
    say("\n== does a running app need an update?")
    fresh = {a["id"]: a for a in scan_apps()}
    shown = False
    for r in records:
        if r["facts"] is None or any(f.startswith(r["id"] + ":") for f in failures):
            continue
        app = fresh.get(r["id"], r["app"])
        facts = inspect(r["facts"]["repo"])[0] or r["facts"]  # HEAD and changes as they are now
        info = analyse(app, facts, ignore_recent=args.ignore_hints)
        verdict, reason = decide_needs(info)
        if info["notes"]:
            shown = True
            print_notes(r["id"], info["notes"])
        if verdict in QUIET:
            continue
        shown = True
        print_needs(r["id"], verdict, reason, facts["repo"])
        if verdict == "restart" and not args.no_restart:
            ok, message = restart_app(app)
            say("      -> %s" % message)
            (done if ok else failures).append("%s: %s" % (r["id"], message))
        else:
            manual.append("%s (%s): %s" % (r["id"], verdict, reason))
    if not shown:
        say("  none")
    say("\n== summary")
    say("done:      " + ("; ".join(done) or "nothing to do"))
    for line in manual:
        say("needs you: " + line)
    for line in failures:
        say("FAILED:    " + line)
    return 1 if failures else 0


LABEL = "com.ruidong.update-apps"


def schedule_paths():
    return (Path("~/Library/LaunchAgents/%s.plist" % LABEL).expanduser(),
            Path("~/Library/Logs/update-apps.log").expanduser())


def installed_script():
    """The skill's stable path (~/.agents/skills/...) rather than wherever the kit happens to live."""
    stable = Path("~/.agents/skills/update-apps/scripts/updateapps.py").expanduser()
    return stable if stable.exists() and stable.resolve() == HERE else HERE


def build_plist(python, script, hour, minute, log):
    return {"Label": LABEL,
            "ProgramArguments": [str(python), str(script), "update"],
            "StartCalendarInterval": {"Hour": hour, "Minute": minute},
            "RunAtLoad": False,
            "ProcessType": "Background",
            "EnvironmentVariables": {"PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin",
                                     "PYTHONUNBUFFERED": "1", "UPDATE_APPS_SCHEDULED": "1"},
            "StandardOutPath": str(log),
            "StandardErrorPath": str(log)}


def next_run(hour, minute, now=None):
    now = now or datetime.datetime.now()
    following = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    return following if following > now else following + datetime.timedelta(days=1)


def launchctl(*args):
    return run(["launchctl"] + list(args), timeout=30)


def cmd_schedule(args):
    plist_path, log = schedule_paths()
    domain = "gui/%d" % os.getuid()
    service = "%s/%s" % (domain, LABEL)
    loaded = lambda: launchctl("print", service)[0] == 0  # noqa: E731
    if args.action == "uninstall":
        launchctl("bootout", service)
        if plist_path.exists():
            plist_path.unlink()
            say("removed %s (the log %s stays)" % (plist_path, log))
        else:
            say("%s was not installed" % LABEL)
        return 0
    if args.action == "install":
        if not (0 <= args.hour <= 23 and 0 <= args.minute <= 59):
            raise Fatal("--hour is 0-23 and --minute 0-59", 2)
        want = plistlib.dumps(build_plist(args.python or sys.executable, installed_script(), args.hour, args.minute, log))
        have = plist_path.read_bytes() if plist_path.exists() else None
        if have != want or not loaded():
            plist_path.parent.mkdir(parents=True, exist_ok=True)
            log.parent.mkdir(parents=True, exist_ok=True)
            if have is not None and have != want:
                shutil.copy2(str(plist_path), "%s.bak-%s" % (plist_path, time.strftime("%Y%m%dT%H%M%S")))
            plist_path.write_bytes(want)
            if loaded():
                launchctl("bootout", service)
                for _ in range(20):  # bootstrap straight after bootout races the old job's teardown
                    if not loaded():
                        break
                    time.sleep(0.5)
            for attempt in range(4):
                code, out, err = launchctl("bootstrap", domain, str(plist_path))
                if code == 0:
                    break
                time.sleep(2)
            else:
                raise Fatal("launchctl bootstrap failed (%s); run `launchctl bootstrap %s %s` yourself"
                            % ((err or out).strip()[-150:], domain, plist_path))
            say("installed %s" % plist_path)
        else:
            say("already installed, unchanged")
    if not plist_path.exists():
        say("%s is not installed (`schedule install`)" % LABEL)
        return 1
    plan = plistlib.loads(plist_path.read_bytes())
    when = plan.get("StartCalendarInterval") or {}
    hour, minute = when.get("Hour", 0), when.get("Minute", 0)
    say("%s: %s, daily at %02d:%02d (next %s)" % (LABEL, "loaded" if loaded() else "NOT loaded",
                                                   hour, minute, next_run(hour, minute).strftime("%Y-%m-%d %H:%M")))
    say("  runs:  %s" % " ".join(plan["ProgramArguments"]))
    say("  log:   %s   (`last` shows the latest run)" % log)
    for line in launchctl("print", service)[1].splitlines():
        if line.strip().startswith(("state =", "runs =", "last exit code =")):
            say("  " + line.strip())
    return 0 if loaded() else 1


def cmd_last(args):
    """The latest run the schedule logged (a manual `update` from a terminal prints to that terminal)."""
    log = schedule_paths()[1]
    if not log.exists():
        say("no log yet: %s" % log)
        return 1
    lines = log.read_text(errors="replace").splitlines()
    starts = [i for i, line in enumerate(lines) if line.startswith("== update-apps ")]
    if not starts:
        say("no run recorded in %s" % log)
        return 1
    block = lines[starts[-1]:]
    for line in block[:150]:
        say(line)
    if not any(line.startswith("== finished") for line in block):
        say("(no 'finished' line: that run did not complete, or is still going)")
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("schedule")
    p.add_argument("action", choices=("install", "uninstall", "status"))
    p.add_argument("--hour", type=int, default=2)
    p.add_argument("--minute", type=int, default=0)
    p.add_argument("--python", help="interpreter the job runs with (default: the one running this)")
    p.set_defaults(func=cmd_schedule)
    p = sub.add_parser("last")
    p.set_defaults(func=cmd_last)
    p = sub.add_parser("status")
    p.add_argument("ids", nargs="*")
    p.add_argument("--no-fetch", action="store_true")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_status)
    p = sub.add_parser("update")
    p.add_argument("ids", nargs="*")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--no-restart", action="store_true")
    p.add_argument("--ignore-hints", action="store_true", help="pull even if another process has its cwd in the checkout")
    p.set_defaults(func=cmd_update)
    p = sub.add_parser("pull")
    p.add_argument("id")
    p.add_argument("--ignore-hints", action="store_true")
    p.set_defaults(func=cmd_pull)
    p = sub.add_parser("needs")
    p.add_argument("id")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_needs)
    p = sub.add_parser("restart")
    p.add_argument("id")
    p.set_defaults(func=cmd_restart)
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except Fatal as exc:
        print("updateapps: %s" % exc, file=sys.stderr)
        return exc.code


if __name__ == "__main__":
    sys.exit(main())
