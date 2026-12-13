#!/usr/bin/env python3
"""thread_hook.py — thread-handoff v2 hook for Claude Code, Codex, and Antigravity.

  UserPromptSubmit (Claude/Codex) / PreInvocation[invocationNum == 0] (Antigravity):
      record turn start (UTC); tell the agent the bound thread, or list the project's threads,
      or report a STORE PROBLEM (dangling link, real legacy directory, missing host tag).
  Stop:
      if the store resolves and no entry published for this session/thread at or after turn start
      exists, block ONCE with a reminder (Claude/Codex: decision="block"; Antigravity:
      decision="continue" only on terminationReason=="NO_TOOL_CALL", guarded by
      continuationActive, executionNum > 0, and local stop_blocked flag).

Fail OPEN (exit 0; emit {} for Antigravity) on any error; finish fast; never write in the repo or store.
Escape hatch: THREAD_HANDOFF_DISABLE=1.
"""
from __future__ import annotations

import datetime as _dt
import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import threadstore as ts  # noqa: E402
import code_sync  # noqa: E402

STATE_DIR = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "thread-handoff"
GRACE_SECONDS = 2
STALE_STATE_DAYS = 14
CMD = "python3 ~/.agents/skills/thread-handoff/scripts/thread.py"


def emit(obj: dict) -> None:
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()


def state_paths(session_id: str) -> tuple[Path, Path, Path]:
    safe = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in session_id)[:80] or "nosession"
    return STATE_DIR / f"{safe}.turn", STATE_DIR / f"{safe}.thread", STATE_DIR / f"{safe}.published.json"


def prune_state() -> None:
    try:
        cutoff = time.time() - STALE_STATE_DAYS * 86400
        for p in STATE_DIR.iterdir():
            if p.is_file() and p.stat().st_mtime < cutoff:
                p.unlink()
    except OSError:
        pass


def utc_of(t: float) -> str:
    return _dt.datetime.fromtimestamp(t, _dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def daily_log_hint(store: ts.Store) -> str:
    if store.local_only:
        return ""
    try:
        env = os.environ.get("DAILY_LOG_DIR")
        root = ts.dropbox_root()
        cfg = Path(env).expanduser() / "config.json" if env else (root / "agent-daily-log" / "config.json" if root else None)
        if not cfg or not cfg.exists() or store.local_only:
            return ""
        repos = json.loads(cfg.read_text(encoding="utf-8")).get("repos", [])
        if any(Path(e).name == store.project and "projects" in Path(e).parts for e in repos):
            return ""
        return f" Project {store.project} is not in the daily log yet: add `projects/{store.project}` to its config.json repos."
    except Exception:
        return ""


def _emit_prompt_ctx(ctx: str, is_agy: bool) -> None:
    if is_agy:
        emit({"injectSteps": [{"systemMessage": {"systemMessage": ctx}}]})
    else:
        emit({"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": ctx}})


def _save_turn(turn_file: Path, payload: dict) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = turn_file.with_name(f"{turn_file.name}.tmp-{os.getpid()}")
    tmp.write_text(json.dumps(payload), encoding="utf-8")
    os.replace(str(tmp), str(turn_file))


def on_prompt(data: dict, is_agy: bool) -> None:
    if os.environ.get("THREAD_HANDOFF_DISABLE"):
        if is_agy:
            emit({})
        return
    if is_agy:
        # Verified by Probe P3: invocationNum is 0-indexed and resets to 0 on every new user turn
        # (even for identical consecutive prompts), increments inside tool loops, and stays >= 1 on Stop continuation.
        inv = data.get("invocationNum")
        if inv is not None and inv != 0:
            emit({})
            return
    session_id = (data.get("conversationId") if is_agy else data.get("session_id")) or data.get("session_id") or "nosession"
    cwd = Path(data.get("cwd") or os.getcwd())
    turn_file, thread_file, _ = state_paths(session_id)
    _save_turn(turn_file, {"start": time.time(), "stop_blocked": False})
    if int(time.time()) % 20 == 0:
        prune_state()
    try:
        host = ts.host_tag(required=False)
        store = ts.resolve_store(cwd, host)
    except ts.StoreError as exc:
        _emit_prompt_ctx(
            f"[thread-handoff] STORE PROBLEM: {exc} Do not write thread records until it is fixed; tell the user.",
            is_agy,
        )
        return
    sync_owner = str(session_id) + ("/" + str(data["agent_id"]) if data.get("agent_id") else "")
    sync_ctx = code_sync.hook_context(cwd, sync_owner)
    if store is None:
        if sync_ctx:
            _emit_prompt_ctx(sync_ctx, is_agy)
        elif is_agy:
            emit({})
        return
    if not host:
        ctx = ("[thread-handoff] This machine has no host tag, so thread writes will refuse. Ask the user to set it "
               "(echo macmini|imac|macstudio|winrig > ~/.config/thread-handoff/host).")
    else:
        bound = thread_file.read_text(encoding="utf-8").strip() if thread_file.exists() else ""
        if bound and (store.path / bound).is_dir():
            ctx = (f"[thread-handoff] Active thread for this session: {bound} (project {store.project}). Before ending "
                   f"this turn publish an entry: `{CMD} log {bound} <<'EOF' … EOF` (bullets, then `## Current state`); "
                   f"publish `{CMD} plan {bound}` if the plan moved. Never edit thread files directly.")
        else:
            rows = []
            for t in store.threads()[-40:]:
                v = t.view()
                if v["status"].lower() != "done":
                    rows.append(f"{t.id} [{v['status']}]")
            listing = "; ".join(rows[-8:]) or "none active"
            ctx = (f"[thread-handoff] Project {store.project} ({store.path}); no thread bound to this session yet. "
                   f"Active/parked: {listing}. If the user names one, RESUME it with `{CMD} show <id>`; otherwise "
                   f"resume the matching active thread or START one with `{CMD} new \"title\"`. Every turn ends with "
                   f"`{CMD} log <id>`.")
            if store.via == "fallback":
                ctx += (f" This folder names no project, so threads go to the catch-all `{store.project}`. If the task "
                        f"belongs to one of [{', '.join(p for p in ts.known_projects(ts.store_root()) if p != store.project)}], first run `{CMD} bind "
                        f"<project>` here (in a git clone: `{CMD} link <project>`), then START the thread; ask the user "
                        f"only if two projects fit. A trivial one-off question needs no thread.")
    ctx += daily_log_hint(store)
    if store.local_only:
        ctx += " Personal project: repo-local threads, excluded from the work daily log; never bind/link to Dropbox."
    if sync_ctx:
        ctx += "\n" + sync_ctx
    _emit_prompt_ctx(ctx, is_agy)


def _session_published(pub_file: Path, store: ts.Store, since: str) -> str | None:
    """Return thread id if this exact session recorded a verified publication >= since in this store."""
    try:
        pub = json.loads(pub_file.read_text(encoding="utf-8"))
        if pub.get("store") != str(store.path.resolve()):
            return None
        tid = pub.get("thread") or ""
        entry = pub.get("entry") or ""
        utc = pub.get("utc") or ""
        if tid and entry and utc >= since and (store.path / tid / "entries" / entry).is_file():
            return tid
    except (OSError, ValueError, TypeError):
        pass
    return None


def _find_recent_entry(store: ts.Store, host: str, since: str, bound: str, expected_agent: str | None) -> str | None:
    """Fallback scan: when session is already bound, inspect ONLY that bound thread so a concurrent chat
    on another thread cannot satisfy this session's Stop gate or hijack thread_file."""
    if bound and (store.path / bound).is_dir():
        dirs = [store.path / bound]
    else:
        dirs = store.thread_dirs()
    newest = None
    for d in dirs:
        try:
            names = os.listdir(d / "entries")
        except OSError:
            continue
        for n in names:
            m = ts.ENTRY_RE.match(n)
            if not m or m["host"] != host or m["utc"] < since:
                continue
            if expected_agent and m["agent"] != expected_agent:
                continue
            if newest is None or m["utc"] > newest[0]:
                newest = (m["utc"], d.name)
    return newest[1] if newest else None


def on_stop(data: dict, is_agy: bool) -> None:
    def allow_stop():
        if is_agy:
            emit({})

    if os.environ.get("THREAD_HANDOFF_DISABLE"):
        allow_stop()
        return
    if is_agy and data.get("terminationReason") != "NO_TOOL_CALL":
        # Never force continuation on USER_CANCELED, ERROR, MAX_INVOCATIONS, TERMINAL_STEP_TYPE, etc.
        allow_stop()
        return
    session_id = (data.get("conversationId") if is_agy else data.get("session_id")) or data.get("session_id") or "nosession"
    cwd = Path(data.get("cwd") or os.getcwd())
    try:
        host = ts.host_tag(required=False)
        store = ts.resolve_store(cwd, host)
    except ts.StoreError:
        allow_stop()
        return                      # problem already reported at prompt time; never trap the agent
    if store is None or not host:
        allow_stop()
        return
    turn_file, thread_file, pub_file = state_paths(session_id)
    try:
        turn_data = json.loads(turn_file.read_text(encoding="utf-8"))
        start = float(turn_data["start"])
    except (OSError, ValueError, KeyError, TypeError):
        allow_stop()
        return
    since = utc_of(start - GRACE_SECONDS)
    bound = thread_file.read_text(encoding="utf-8").strip() if thread_file.exists() else ""
    published_thread = _session_published(pub_file, store, since)
    if not published_thread:
        expected_agent = "antigravity" if is_agy else (os.environ.get("THREAD_HANDOFF_AGENT") or None)
        published_thread = _find_recent_entry(store, host, since, bound, expected_agent)
    if published_thread:
        try:
            thread_file.write_text(published_thread, encoding="utf-8")
        except OSError:
            pass
        allow_stop()
        return
    # Single-block loop guard:
    # Probe P3 found Antigravity keeps continuationActive=False even on forced continuations while executionNum increments 0..10.
    if is_agy:
        if data.get("continuationActive") or int(data.get("executionNum") or 0) > 0 or bool(turn_data.get("stop_blocked")):
            allow_stop()
            return
    else:
        if data.get("stop_hook_active"):
            return
    if store.via in ("fallback", "icloud-local") and not bound and not store.path.exists():
        allow_stop()
        return                      # a read-only/trivial visit must not create a personal store
    if store.via == "fallback" and not bound:
        allow_stop()
        return                      # catch-all store and this session has no thread there yet: nothing to enforce
    target = bound or "<thread-id>"
    reason = (
        f"thread-handoff gate: no thread entry was published this turn (project {store.project}). Before finishing run "
        f"`{CMD} log {target} <<'EOF'` with 1–6 bullets (done / decided / failed / next, exact paths and errors) "
        f"followed by `## Current state` (Working on / Next action / Blockers / Repo state), then `EOF`. "
        f"If no thread fits, `{CMD} new \"title\"` first. Then end the turn."
    )
    if is_agy:
        try:
            turn_data["stop_blocked"] = True
            _save_turn(turn_file, turn_data)
        except OSError:
            pass
        emit({"decision": "continue", "reason": reason})
    else:
        emit({"decision": "block", "reason": reason})


def main() -> None:
    raw = ""
    is_agy = False
    try:
        raw = sys.stdin.read()
        data = json.loads(raw) if raw.strip() else {}
    except (OSError, ValueError):
        if '"hookEventName"' in raw:
            emit({})
        return
    is_agy = "hookEventName" in data
    try:
        event = (data.get("hookEventName") if is_agy else data.get("hook_event_name")) or ""
        if event in ("UserPromptSubmit", "PreInvocation"):
            on_prompt(data, is_agy)
        elif event == "Stop":
            on_stop(data, is_agy)
        elif is_agy:
            emit({})
    except Exception:
        if is_agy:
            emit({})


if __name__ == "__main__":
    try:
        main()
    except Exception:
        pass
    sys.exit(0)
