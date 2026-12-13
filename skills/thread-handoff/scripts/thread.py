#!/usr/bin/env python3
"""thread.py — thread-handoff v2 (append-only entries; same commands under Claude Code and Codex).

Usage:
  thread.py where                                  show the resolved store, project and host (diagnostics)
  thread.py new "Short title" [--slug s]           create a thread (prints its id)
  thread.py list [--json] [--all]                  threads with status / updated / next action
  thread.py show <thread> [--log N] [--json]       merged view: plan, current state, log (read this to RESUME)
  thread.py log <thread> [--kind handoff]  < body  publish this turn's entry (stdin: bullets, optional "## Current state")
  thread.py plan <thread> < plan.md                publish a new full plan snapshot (latest wins)
  thread.py status <thread> active|parked|done     publish a status entry
  thread.py stamp                                  print a stamp heading and repo-state line
  thread.py link <project> [--repo PATH]           point a clone's .threads at projects/<project>/threads
  thread.py wait-handoff <thread> --after UTC [--timeout S]

The store is never edited by hand: every write is a new file under <thread>/entries/, named with this
machine's host tag; nothing is ever rewritten. See SKILL.md.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import threadstore as ts  # noqa: E402

TEMPLATES = Path(__file__).resolve().parent.parent / "templates"


def _record_session_publish(store_path: Path, thread_id: str, entry_path: Path) -> None:
    """Record a host-local per-session publication marker so concurrent chats cannot satisfy each other's Stop gate."""
    sid = (os.environ.get("ANTIGRAVITY_CONVERSATION_ID")
           or os.environ.get("CLAUDE_CODE_SESSION_ID")
           or os.environ.get("CODEX_THREAD_ID")
           or os.environ.get("CODEX_SESSION_ID"))
    if not sid:
        return
    try:
        cache = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "thread-handoff"
        cache.mkdir(parents=True, exist_ok=True)
        safe = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in sid)[:80] or "nosession"
        m = ts.ENTRY_RE.match(entry_path.name)
        utc = m["utc"] if m else ts.utc_now()
        dst = cache / f"{safe}.published.json"
        tmp = dst.with_name(f"{dst.name}.tmp-{os.getpid()}")
        tmp.write_text(json.dumps({
            "store": str(store_path.resolve()),
            "thread": thread_id,
            "entry": entry_path.name,
            "utc": utc,
        }) + "\n", encoding="utf-8")
        os.replace(str(tmp), str(dst))
    except OSError:
        pass


def store_or_die(args) -> ts.Store:
    try:
        host = ts.host_tag(required=False)
        st = ts.resolve_store(Path(args.root) if args.root else None, host)
    except ts.StoreError as exc:
        sys.exit(f"thread-handoff: STORE PROBLEM — {exc}\nDo not write thread records until this is fixed; tell the user.")
    if st is None:
        sys.exit("thread-handoff: no thread store here. In a repo clone run `thread.py link <project>`; in any other "
                 "folder run `thread.py bind <project>`. Ask the user which project.")
    return st


def writer(args) -> tuple[ts.Store, str, str]:
    st = store_or_die(args)
    try:
        host = ts.host_tag(required=True)
    except ts.StoreError as exc:
        sys.exit(f"thread-handoff: {exc}")
    st.prepare_write()
    return st, host, (getattr(args, "agent", None) or ts.detect_agent())


def read_stdin() -> str:
    if sys.stdin.isatty():
        sys.exit("thread-handoff: pipe the entry text on stdin (e.g. a heredoc)")
    return sys.stdin.read()


def cmd_where(args):
    try:
        host = ts.host_tag(required=False)
        st = ts.resolve_store(Path(args.root) if args.root else None, host)
        print(f"host tag:     {host or 'UNSET (writes will refuse)'}")
        print(f"dropbox root: {ts.dropbox_root()}")
        print(f"store root:   {ts.store_root()}")
        print(f"store:        {st}" if st else "store:        none here")
    except ts.StoreError as exc:
        print(f"STORE PROBLEM: {exc}")
        sys.exit(2)


def cmd_new(args):
    st, host, agent = writer(args)
    slug = args.slug or (re.sub(r"[^a-z0-9]+", "-", args.title.lower()).strip("-")[:40].rstrip("-") or "thread")
    th = st.new_thread(args.title, slug, host, agent)
    tpl = (TEMPLATES / "plan.md").read_text(encoding="utf-8")
    stamp, rs = ts.stamp_line(agent)
    tpl = tpl.replace("{{title}}", args.title).replace("{{id}}", th.id).replace("{{datetime}}", ts.local_now()) \
             .replace("{{agent}}", agent).replace("{{machine}}", ts.machine_name()).replace("{{project}}", st.project) \
             .replace("{{branch}}", rs["branch"])
    th.write_entry("plan", tpl, host, agent)
    p_log = th.write_entry("log", f"{stamp}\n- Thread created.\n", host, agent)
    _record_session_publish(st.path, th.id, p_log)
    print(f"created thread: {th.id}\n  path: {th.path}\n  project: {st.project}")
    print(f"next: write the real plan with `thread.py plan {th.id} <<'EOF' … EOF` (Goal, Context, Approach, Steps), "
          f"and end every turn with `thread.py log {th.id} <<'EOF' … EOF`.")


def summarize(v: dict) -> dict:
    cur = v["current"]
    return {"id": v["id"], "status": v["status"], "title": v["title"], "path": v["path"],
            "updated": cur.get("updated", "?"), "next": cur.get("next action", "?"), "working": cur.get("working on", "?"),
            "last_entry_utc": v["last_entry_utc"]}


def cmd_list(args):
    st = store_or_die(args)
    rows = [summarize(t.view()) for t in st.threads()]
    if not args.all:
        rows = [r for r in rows if r["status"].lower() != "done"] or rows[-5:]
    if args.json:
        print(json.dumps(rows, indent=2))
        return
    if not rows:
        print(f"no threads in {st.path}")
        return
    order = {"active": 0, "parked": 1, "done": 2}
    rows.sort(key=lambda r: (order.get(r["status"].lower(), 9), r["id"]))
    print(f"project {st.project}: {st.path}")
    for r in rows:
        print(f"[{r['status']:>6}] {r['id']}  — {r['title']}\n         updated: {r['updated']}\n         next:    {r['next']}")


def cmd_show(args):
    st = store_or_die(args)
    try:
        v = st.find(args.thread).view()
    except ts.StoreError as exc:
        sys.exit(str(exc))
    if args.json:
        print(json.dumps(v, indent=2, ensure_ascii=False))
        return
    print(f"# {v['title']}   [{v['status']}]   {v['id']}\n{v['path']}\n")
    print("## Current state")
    for k, val in v["current"].items():
        print(f"- {k}: {val}")
    print("\n## Plan (latest)\n" + (v["plan_text"].strip() or "(none)") + "\n")
    print(f"## Log (last {args.log} of {len(v['entries'])})")
    for e in v["entries"][-args.log:]:
        head = " · ".join(x for x in (f"{e['date']} {e['time']} {e['tz']}".strip(), e["agent"], e["machine"], e["extra"]) if x)
        print(f"### {head}" + (f"   [{e.get('kind')}]" if e.get("kind") not in (None, "log") else ""))
        for b in e["bullets"]:
            print(f"- {b}")
    if v["skipped"]:
        print("\n(skipped entries: " + "; ".join(v["skipped"]) + ")")


def normalize_log(body: str, agent: str) -> str:
    log, sep, cur = ("\n" + body.strip("\n")).partition("\n## Current state")
    lines = [l for l in log.strip("\n").splitlines()]
    if not lines or not ts.STAMP_RE.match(lines[0]):
        stamp, _ = ts.stamp_line(agent)
        lines.insert(0, stamp)
    bullets = [l for l in lines[1:] if l.strip()]
    if not bullets:
        sys.exit("thread-handoff: the entry needs at least one `- ` bullet (what was done / decided / next)")
    fixed = [lines[0]] + [l if re.match(r"^\s*([-*+]\s|\|)", l) or not l.strip() else "- " + l.strip() for l in lines[1:]]
    out = "\n".join(fixed).rstrip() + "\n"
    if sep:
        out += "\n## Current state" + cur.rstrip() + "\n"
    return out


def cmd_log(args):
    st, host, agent = writer(args)
    th = st.find(args.thread)
    p = th.write_entry(args.kind, normalize_log(read_stdin(), agent), host, agent)
    _record_session_publish(st.path, th.id, p)
    print(f"published {p}")


def cmd_plan(args):
    st, host, agent = writer(args)
    th = st.find(args.thread)
    text = read_stdin()
    if not text.lstrip().startswith("# "):
        sys.exit("thread-handoff: a plan snapshot starts with '# Title' and contains the whole plan (latest wins)")
    p = th.write_entry("plan", text, host, agent)
    _record_session_publish(st.path, th.id, p)
    print(f"published {p}")


def cmd_status(args):
    st, host, agent = writer(args)
    th = st.find(args.thread)
    stamp, _ = ts.stamp_line(agent)
    p = th.write_entry("status", f"{stamp}\n- Status → {args.value}.\n", host, agent, {"status": args.value})
    _record_session_publish(st.path, th.id, p)
    print(f"{th.id}: status → {args.value}  ({p.name})")


def cmd_stamp(args):
    agent = getattr(args, "agent", None) or ts.detect_agent()
    stamp, rs = ts.stamp_line(agent)
    print(stamp)
    print(f"- Repo state: `{rs['branch']}` @ `{rs['sha']}` · uncommitted: {rs['dirty']}")


def cmd_link(args):
    repo = ts.main_worktree_root(Path(args.repo).expanduser() if args.repo else Path.cwd())
    if repo is not None and ts.icloud_scope(repo) is not None:
        sys.exit("thread-handoff: iCloud projects use a repo-local .threads directory; run `thread.py new` "
                 "to initialize it. Do not link personal threads to Dropbox.")
    root = ts.store_root()
    if repo is None or root is None:
        sys.exit("thread-handoff: run inside a git clone, with the store root known (Dropbox, or THREAD_STORE_ROOT)")
    if any(c == "Dropbox" or c.startswith("Dropbox") for c in repo.parts):
        sys.exit(f"thread-handoff: {repo} is inside Dropbox; link only clones outside Dropbox")
    target = root / "projects" / args.project / "threads"
    if not target.is_dir():
        sys.exit(f"thread-handoff: {target} does not exist")
    link = repo / ".threads"
    if ts.is_link(link):
        if link.resolve() == target.resolve():
            print(f"{link} already -> {target}")
            return
        if args.relink:
            (os.rmdir if os.name == "nt" else os.unlink)(link)   # removes the link only, never the target
        else:
            sys.exit(f"{link} -> {link.resolve()}; pass --relink to repoint it")
    elif link.exists():
        sys.exit(f"thread-handoff: {link} is a real file/directory; move it aside first (never delete records)")
    ts.make_link(target, link)
    excl = repo / ".git" / "info" / "exclude"
    lines = excl.read_text(encoding="utf-8").splitlines() if excl.exists() else []
    if "/.threads" not in lines:
        with excl.open("a", encoding="utf-8", newline="\n") as fh:
            fh.write(("\n" if lines and lines[-1] else "") + "/.threads\n")
    print(f"linked {link} -> {target}")


def cmd_bind(args):
    folder = Path(args.dir).expanduser().resolve() if args.dir else Path.cwd().resolve()
    if ts.icloud_scope(ts.main_worktree_root(folder) or folder) is not None:
        sys.exit("thread-handoff: iCloud projects keep threads local; run `thread.py new` here. "
                 "Do not bind personal threads to a Dropbox project.")
    root = ts.store_root()
    if root is None:
        sys.exit("thread-handoff: cannot find the store root (Dropbox, or THREAD_STORE_ROOT)")
    if ts.main_worktree_root(folder) is not None:
        sys.exit(f"thread-handoff: {folder} is inside a git clone; run `thread.py link {args.project}` there")
    if ts.project_from_path(folder, root):
        sys.exit(f"thread-handoff: {folder} is under projects/<project>/ and already belongs to that project")
    target = root / "projects" / args.project / "threads"
    if not re.fullmatch(r"[A-Za-z0-9._-]+", args.project) or not target.is_dir():
        sys.exit(f"thread-handoff: no project {args.project!r}; projects: {', '.join(ts.known_projects(root))}")
    marker = folder / ".threads-project"
    old = marker.read_text(encoding="utf-8").strip() if marker.is_file() else ""
    if old == args.project:
        print(f"{folder} already bound to {args.project}")
        return
    if old and not args.rebind:
        sys.exit(f"thread-handoff: {folder} is bound to {old!r}; pass --rebind to repoint it")
    marker.write_text(args.project + "\n", encoding="utf-8")
    print(f"bound {folder} -> project {args.project}; start the thread with `thread.py new \"title\"`")


def cmd_wait_handoff(args):
    st = store_or_die(args)
    th = st.find(args.thread)
    deadline = time.time() + args.timeout
    while time.time() < deadline:
        good, _ = th.entry_files()
        hits = [p for m, p in good if m["kind"] == "handoff" and m["utc"] > args.after]
        if hits:
            print(hits[0])
            return
        time.sleep(min(args.poll, max(0.1, deadline - time.time())))
    sys.exit(f"thread-handoff: no handoff entry after {args.after} within {args.timeout}s")


def main(argv=None):
    p = argparse.ArgumentParser(prog="thread.py", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--root", help="directory to resolve the store from (default: cwd)")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("where"); s.set_defaults(fn=cmd_where)
    s = sub.add_parser("new"); s.add_argument("title"); s.add_argument("--slug"); s.add_argument("--agent"); s.set_defaults(fn=cmd_new)
    s = sub.add_parser("list"); s.add_argument("--json", action="store_true"); s.add_argument("--all", action="store_true"); s.set_defaults(fn=cmd_list)
    s = sub.add_parser("show"); s.add_argument("thread"); s.add_argument("--log", type=int, default=5); s.add_argument("--json", action="store_true"); s.set_defaults(fn=cmd_show)
    s = sub.add_parser("log"); s.add_argument("thread"); s.add_argument("--kind", choices=["log", "handoff"], default="log"); s.add_argument("--agent"); s.set_defaults(fn=cmd_log)
    s = sub.add_parser("plan"); s.add_argument("thread"); s.add_argument("--agent"); s.set_defaults(fn=cmd_plan)
    s = sub.add_parser("status"); s.add_argument("thread"); s.add_argument("value", choices=list(ts.STATUSES)); s.add_argument("--agent"); s.set_defaults(fn=cmd_status)
    s = sub.add_parser("stamp"); s.add_argument("slug", nargs="?"); s.add_argument("--agent"); s.set_defaults(fn=cmd_stamp)
    s = sub.add_parser("link"); s.add_argument("project"); s.add_argument("--repo"); s.add_argument("--relink", action="store_true"); s.set_defaults(fn=cmd_link)
    s = sub.add_parser("bind"); s.add_argument("project"); s.add_argument("--dir"); s.add_argument("--rebind", action="store_true"); s.set_defaults(fn=cmd_bind)
    s = sub.add_parser("wait-handoff"); s.add_argument("thread"); s.add_argument("--after", required=True)
    s.add_argument("--timeout", type=float, default=600); s.add_argument("--poll", type=float, default=5); s.set_defaults(fn=cmd_wait_handoff)
    args = p.parse_args(argv)
    args.fn(args)


if __name__ == "__main__":
    main()
