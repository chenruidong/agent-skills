#!/usr/bin/env python3
"""thread.py — thread-handoff v2 (append-only entries; same commands under Claude Code and Codex).

Usage:
  thread.py where                                  show the resolved store, project and host (diagnostics)
  thread.py new "Short title" [--slug s]           create a thread (prints its id)
  thread.py list [--json] [--all]                  threads with status / updated / next action
  thread.py show <thread> [--log N] [--requests N] [--json]
                                                   merged view: plan, current state, log (read this to RESUME);
                                                   --requests N also prints the user's last N prompts
  thread.py log <thread> [--kind handoff]  < body  publish this turn's entry (stdin: bullets, optional "## Current state")
  thread.py plan <thread> < plan.md                publish a new full plan snapshot (latest wins)
  thread.py status <thread> active|parked|done     publish a status entry
  thread.py summarize <thread> <id>  < summary     file the summary of a prompt over 20,000 characters
  thread.py stamp                                  print a stamp heading and repo-state line
  thread.py link <project> [--repo PATH]           point a clone's .threads at projects/<project>/threads
  thread.py bind <project> [--dir PATH]            give one plain folder a project (never home, ~/code or projects/)
  thread.py --root <repo> new "Short title"        start a repo's thread from another folder (such as ~/code)
  thread.py wait-handoff <thread> --after UTC [--timeout S]

The store is never edited by hand: every write is a new file under <thread>/entries/ (or requests/), named
with this machine's host tag; nothing is ever rewritten. log/new/plan/status also file this session's spooled
user prompts verbatim under <thread>/requests/. See SKILL.md.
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
    """Record a host-local per-session publication marker so concurrent chats cannot satisfy each other's Stop gate.
    A nested run (two clients' ids) records nothing, so it cannot rebind the chat that launched it; its own Stop
    hook recognises the entry by the ids in it."""
    sessions = ts.env_sessions()
    if len(sessions) != 1:
        return
    sid = next(iter(sessions.values()))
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


def _filing_session(quiet: bool = False) -> str | None:
    """The session whose spooled prompts this run may file. A nested run (an agent launched by another agent sees
    two clients' session ids) files nothing: the outer session files its user's prompts itself."""
    sessions = ts.env_sessions()
    if len(sessions) == 1:
        return next(iter(sessions.values()))
    if not sessions and not quiet and ts.detect_agent() != "agent":
        print("thread-handoff: no agent session id in the environment, so this session's prompts were not filed.",
              file=sys.stderr)
    return None


def _pending_big(sid: str | None, local_only: bool) -> list:
    return [m["id"] for m, _ in ts.spool_files(sid, local_only) if m["big"]] if sid else []


def _file_requests(st: ts.Store, th: ts.Thread, host: str, agent: str) -> list:
    """File this session's pending prompts (oldest first) under th/requests/; return their ids. Prompts over the
    limit wait for `summarize`. Prompts typed in a personal (local-only) project are never filed into a shared
    store, nor shared ones into a personal store. A failure never blocks the caller's entry: the spool file
    stays for the next write."""
    sid = _filing_session()
    if not sid:
        return []
    other = len(ts.spool_files(sid, not st.local_only))
    if other:
        kind = "shared (work)" if st.local_only else "personal (iCloud)"
        print(f"thread-handoff: {other} prompt(s) typed in a {kind} project stay in the spool; they are filed only "
              f"by a thread of that kind.", file=sys.stderr)
    filed = []
    for m, p in ts.spool_files(sid, st.local_only):
        if m["big"]:
            continue
        try:
            rec = ts.read_spool(p)
        except FileNotFoundError:
            continue                                     # a concurrent run filed it
        except (OSError, ValueError) as exc:
            print(f"thread-handoff: unreadable spool file {p}: {exc}; set aside as .bad-{p.name}", file=sys.stderr)
            try:
                os.replace(str(p), str(p.with_name(".bad-" + p.name)))
            except OSError:
                pass
            continue
        try:
            kind = th.file_prompt(rec, host, agent)
        except (OSError, ValueError, ts.StoreError) as exc:
            print(f"thread-handoff: could not file request {rec['id']}: {exc} (kept for the next write)", file=sys.stderr)
            continue
        try:
            os.unlink(p)
        except FileNotFoundError:
            pass
        except OSError as exc:
            print(f"thread-handoff: filed request {rec['id']} but could not remove {p}: {exc}", file=sys.stderr)
        if kind == "request":
            filed.append(rec["id"])
    return filed


def _req_meta(ids: list, extra: dict | None = None) -> dict | None:
    meta = dict(extra or {})
    if ids:
        meta["requests"] = " ".join(ids)
    return meta or None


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


def locate(st: ts.Store, ref: str) -> tuple[ts.Store, ts.Thread]:
    try:
        return ts.find_thread(st, ref)
    except ts.StoreError as exc:
        sys.exit(f"thread-handoff: {exc}")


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
        for m in ts.ignored_markers(Path(args.root or Path.cwd()).resolve(), ts.store_root()):
            print(f"ignored:      {m} ({m.read_text(encoding='utf-8').strip()}): this folder holds many projects")
    except ts.StoreError as exc:
        print(f"STORE PROBLEM: {exc}")
        sys.exit(2)


def cmd_new(args):
    st, host, agent = writer(args)
    slug = args.slug or (re.sub(r"[^a-z0-9]+", "-", args.title.lower()).strip("-")[:40].rstrip("-") or "thread")
    th = st.new_thread(args.title, slug, host, agent)
    tpl = (TEMPLATES / "plan.md").read_text(encoding="utf-8")
    stamp, rs = ts.stamp_line(agent, Path(args.root) if args.root else None)
    tpl = tpl.replace("{{title}}", args.title).replace("{{id}}", th.id).replace("{{datetime}}", ts.local_now()) \
             .replace("{{agent}}", agent).replace("{{machine}}", ts.machine_name()).replace("{{project}}", st.project) \
             .replace("{{branch}}", rs["branch"])
    th.write_entry("plan", tpl, host, agent)
    ids = _file_requests(st, th, host, agent)
    p_log = th.write_entry("log", f"{stamp}\n- Thread created.\n", host, agent, _req_meta(ids))
    _record_session_publish(st.path, th.id, p_log)
    print(f"created thread: {th.id}\n  path: {th.path}\n  project: {st.project}")
    repo = ts.main_worktree_root(Path(args.root) if args.root else Path.cwd())
    if st.via == "repo" and repo is not None and ts.code_root() in repo.parents:
        try:                             # pins the project even if the repo is renamed or gets a remote later
            link_clone(repo, st.path)
            print(f"  linked: {repo / '.threads'}")
        except OSError as exc:           # e.g. a sandbox; the name still resolves to the same project
            print(f"thread-handoff: could not link {repo / '.threads'}: {exc}", file=sys.stderr)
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
    st, th = locate(st, args.thread)
    try:
        v = th.view()
    except ts.StoreError as exc:
        sys.exit(str(exc))
    reqs = th.requests()
    shown = reqs[-args.requests:] if args.requests > 0 else []
    autos = th.automated()
    if args.json:
        v["requests_count"], v["automated_count"] = len(reqs), len(autos)
        if args.automated > 0:
            v["automated"] = [{k: r[k] for k in ("id", "utc", "local", "host", "agent", "source", "chars", "file", "body")}
                              for r in autos[-args.automated:]]
        if shown:
            v["requests"] = [{k: r[k] for k in ("id", "utc", "local", "host", "agent", "mode", "chars", "file", "body")}
                             for r in shown]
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
    if reqs and not shown:
        print(f"\n({len(reqs)} user request(s) recorded; `--requests 5` prints the latest)")
    if shown:
        print(f"\n## Requests (last {len(shown)} of {len(reqs)})")
        for r in shown:
            label = {"summary": "summary of ", "cited": "cited in a relay, "}.get(r["mode"], "")
            print(f"### {r['local'] or r['utc']} · {r['agent']} · {r['host']} · {label}{r['chars']} chars · {r['id']}")
            sys.stdout.write(r["body"] if r["body"].endswith("\n") else r["body"] + "\n")
    if autos and args.automated <= 0:
        print(f"\n({len(autos)} automated message(s) recorded apart, not from the user; `--automated 5` prints the latest)")
    if args.automated > 0:
        print(f"\n## Automated messages, not from the user (last {min(args.automated, len(autos))} of {len(autos)})")
        for r in autos[-args.automated:]:
            print(f"### {r['local'] or r['utc']} · AUTOMATED: {r['source']} · {r['host']} · {r['chars']} chars · {r['id']}")
            sys.stdout.write(r["body"] if r["body"].endswith("\n") else r["body"] + "\n")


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
    st, th = locate(st, args.thread)
    body = normalize_log(read_stdin(), agent)
    sid = _filing_session(quiet=True)
    big = _pending_big(sid, st.local_only)
    if big:
        sys.exit(f"thread-handoff: request(s) {', '.join(big)} are over {ts.REQUEST_LIMIT:,} characters and need a "
                 f"summary first; nothing was written. For each run\n"
                 f"  thread.py summarize {th.id} <id> <<'EOF'\n"
                 f"  <objective, constraints, decisions, requested deliverables>\n  EOF\n"
                 f"The full text is in {ts.spool_dir(sid)}. Then publish this log again.")
    ids = _file_requests(st, th, host, agent)
    p = th.write_entry(args.kind, body, host, agent, _req_meta(ids))
    _record_session_publish(st.path, th.id, p)
    print(f"published {p}")
    if ids:
        print(f"filed {len(ids)} user request(s): {' '.join(ids)}")


def cmd_plan(args):
    st, host, agent = writer(args)
    st, th = locate(st, args.thread)
    text = read_stdin()
    if not text.lstrip().startswith("# "):
        sys.exit("thread-handoff: a plan snapshot starts with '# Title' and contains the whole plan (latest wins)")
    ids = _file_requests(st, th, host, agent)
    p = th.write_entry("plan", text, host, agent, _req_meta(ids))
    _record_session_publish(st.path, th.id, p)
    print(f"published {p}")


def cmd_status(args):
    st, host, agent = writer(args)
    st, th = locate(st, args.thread)
    stamp, _ = ts.stamp_line(agent)
    ids = _file_requests(st, th, host, agent)
    p = th.write_entry("status", f"{stamp}\n- Status → {args.value}.\n", host, agent, _req_meta(ids, {"status": args.value}))
    _record_session_publish(st.path, th.id, p)
    print(f"{th.id}: status → {args.value}  ({p.name})")


def cmd_summarize(args):
    st, host, agent = writer(args)
    st, th = locate(st, args.thread)
    summary = read_stdin()
    if not summary.strip():
        sys.exit("thread-handoff: pipe the summary on stdin (objective, constraints, decisions, requested deliverables)")
    sid = _filing_session(quiet=True)
    if not sid:
        sys.exit("thread-handoff: cannot tell which session's request this is (need exactly one agent session id "
                 "in the environment)")
    hits = [p for m, p in ts.spool_files(sid, st.local_only) if m["id"] == args.id]
    if not hits:
        if any(m["id"] == args.id for m, _ in ts.spool_files(sid)):
            sys.exit(f"thread-handoff: request {args.id} was typed in a {'shared' if st.local_only else 'personal'} "
                     "project; summarize it into a thread of that kind")
        sys.exit(f"thread-handoff: no pending request {args.id} for this session (already filed, or another session's)")
    try:
        rec = ts.read_spool(hits[0])
    except (OSError, ValueError) as exc:
        sys.exit(f"thread-handoff: cannot read {hits[0]}: {exc}")
    if rec["chars"] <= ts.REQUEST_LIMIT:
        sys.exit(f"thread-handoff: request {args.id} is {rec['chars']} characters; it is filed verbatim by the next "
                 "log/plan/status, so it needs no summary")
    out = th.write_request(rec, host, agent, mode="summary", body=summary.rstrip("\n") + "\n")
    os.unlink(hits[0])
    print(f"filed summary of request {args.id} ({rec['chars']} chars) -> {out}")


def cmd_stamp(args):
    agent = getattr(args, "agent", None) or ts.detect_agent()
    stamp, rs = ts.stamp_line(agent)
    print(stamp)
    print(f"- Repo state: `{rs['branch']}` @ `{rs['sha']}` · uncommitted: {rs['dirty']}")


def link_clone(repo: Path, target: Path) -> None:
    """Ignore `.threads` in this clone, then make the link."""
    excl = repo / ".git" / "info" / "exclude"
    lines = excl.read_text(encoding="utf-8").splitlines() if excl.exists() else []
    if "/.threads" not in lines:
        excl.parent.mkdir(exist_ok=True)
        with excl.open("a", encoding="utf-8", newline="\n") as fh:
            fh.write(("\n" if lines and lines[-1] else "") + "/.threads\n")
    ts.make_link(target, repo / ".threads")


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
    link_clone(repo, target)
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
    if ts.is_container(folder, root):
        sys.exit(f"thread-handoff: {folder} holds many projects; a marker here would send every repo and folder below "
                 f"it to {args.project!r}. Start the thread in the repo instead: `thread.py --root <repo> new \"title\"` "
                 f"(each repo in ~/code has its own project). Work that belongs to no repo goes to `{ts.SCRATCH_PROJECT}`.")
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
    st, th = locate(st, args.thread)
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
    s = sub.add_parser("show"); s.add_argument("thread"); s.add_argument("--log", type=int, default=5); s.add_argument("--requests", type=int, default=0); s.add_argument("--automated", type=int, default=0)
    s.add_argument("--json", action="store_true"); s.set_defaults(fn=cmd_show)
    s = sub.add_parser("log"); s.add_argument("thread"); s.add_argument("--kind", choices=["log", "handoff"], default="log"); s.add_argument("--agent"); s.set_defaults(fn=cmd_log)
    s = sub.add_parser("plan"); s.add_argument("thread"); s.add_argument("--agent"); s.set_defaults(fn=cmd_plan)
    s = sub.add_parser("status"); s.add_argument("thread"); s.add_argument("value", choices=list(ts.STATUSES)); s.add_argument("--agent"); s.set_defaults(fn=cmd_status)
    s = sub.add_parser("summarize"); s.add_argument("thread"); s.add_argument("id"); s.add_argument("--agent"); s.set_defaults(fn=cmd_summarize)
    s = sub.add_parser("stamp"); s.add_argument("slug", nargs="?"); s.add_argument("--agent"); s.set_defaults(fn=cmd_stamp)
    s = sub.add_parser("link"); s.add_argument("project"); s.add_argument("--repo"); s.add_argument("--relink", action="store_true"); s.set_defaults(fn=cmd_link)
    s = sub.add_parser("bind"); s.add_argument("project"); s.add_argument("--dir"); s.add_argument("--rebind", action="store_true"); s.set_defaults(fn=cmd_bind)
    s = sub.add_parser("wait-handoff"); s.add_argument("thread"); s.add_argument("--after", required=True)
    s.add_argument("--timeout", type=float, default=600); s.add_argument("--poll", type=float, default=5); s.set_defaults(fn=cmd_wait_handoff)
    args = p.parse_args(argv)
    args.fn(args)


if __name__ == "__main__":
    main()
