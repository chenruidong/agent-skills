#!/usr/bin/env python3
"""codex_astra.py — Headless Codex (GPT-6.3-Astra) subagent orchestrator CLI.

Manages persistent Codex threads for Neon-orchestrated hillclimbing and general
delegation: live quota checks, fresh runs, mid-run steering (resume), branching
(fork, e.g. moonshot threads), and thread status/reply inspection.

Subcommands:
  budget                        Read live Codex rate limits (zero quota cost)
  run <label> [options]         Start a new Codex thread (default: gpt-6.3-astra)
  steer <label> [options]       Resume and steer an existing thread by label/UUID
  fork <src> <dst> [options]    Fork an existing thread into a new named thread
  status [label] [--json]       Show tracked threads or one thread's turn log
  read <label> [--turn N]       Print a thread's latest (or Nth) reply markdown
  delete <label>                Delete local tracking files for a thread label
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

VERSION = "codex-astra v1"
DEFAULT_MODEL = "gpt-6.3-astra"
DEFAULT_EFFORT = "high"
VALID_EFFORTS = ("low", "medium", "high", "xhigh", "max", "ultra", "persistent")
LABEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$")
UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)

# Rate-limit thresholds (percent used), aligned with codex-budget v1.
AMBER_5H, RED_5H = 70, 90
AMBER_WK, RED_WK = 85, 95
AHEAD_OF_PACE = 25
SURPLUS_HOURS = 24
SURPLUS_MAX_WK = 70

DRY_FLAGS = [
    "-c", "mcp_servers={}",
    "--disable", "plugins",
    "--disable", "apps",
    "--disable", "plugin_discovery_prefetch",
    "--disable", "remote_plugin",
    "--disable", "plugin_sharing",
    "--disable", "browser_use",
    "--disable", "browser_use_external",
    "--disable", "computer_use",
    "--disable", "image_generation",
    "--disable", "in_app_browser",
    "--disable", "skill_search",
    "--disable", "skill_mcp_dependency_install",
]


def state_root() -> Path:
    base = os.environ.get("CODEX_ASTRA_HOME")
    return Path(base).expanduser() if base else (Path.home() / ".codex-astra")


def threads_dir() -> Path:
    return state_root() / "threads"


def validate_label(label: str) -> str:
    if not LABEL_RE.match(label):
        raise SystemExit(
            f"codex-astra: invalid label {label!r} (use 1-80 chars of [A-Za-z0-9._-], starting with alphanumeric)"
        )
    return label


def now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def atomic_write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def read_prompt(prompt_file: str | None, message: str | None) -> str:
    if prompt_file and message:
        raise SystemExit("codex-astra: pass either --prompt-file or --message, not both")
    if prompt_file:
        if prompt_file == "-":
            text = sys.stdin.read()
        else:
            p = Path(prompt_file).expanduser()
            if not p.is_file():
                raise SystemExit(f"codex-astra: prompt file not found: {p}")
            text = p.read_text(encoding="utf-8")
    elif message is not None:
        text = message
    elif not sys.stdin.isatty():
        text = sys.stdin.read()
    else:
        raise SystemExit("codex-astra: provide --prompt-file, --message, or stdin")
    if not text.strip():
        raise SystemExit("codex-astra: prompt is empty")
    return text


def build_subagent_env() -> dict:
    env = dict(os.environ)
    # Documented escape hatch in thread_hook.py: prevents headless subagents from
    # being looped by the thread-handoff Stop hook while keeping HPC cluster guards active.
    env["THREAD_HANDOFF_DISABLE"] = "1"
    return env


def parse_events(events_path: Path) -> tuple[str | None, dict, int]:
    thread_id = None
    usage: dict[str, int | float] = {}
    errors = 0
    if not events_path.is_file():
        return thread_id, usage, errors
    with events_path.open("r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if not thread_id and e.get("thread_id"):
                thread_id = e["thread_id"]
            if e.get("type") == "turn.completed" and isinstance(e.get("usage"), dict):
                for k, v in e["usage"].items():
                    if isinstance(v, (int, float)):
                        usage[k] = usage.get(k, 0) + v
            if e.get("type") in ("error", "turn.failed"):
                errors += 1
    return thread_id, usage, errors


def approval_flags(sandbox: str) -> list[str]:
    if sandbox == "read-only":
        return ["-c", 'approval_policy="never"']
    return [
        "-c", 'approval_policy="on-request"',
        "-c", 'approvals_reviewer="guardian_subagent"',
    ]


def strip_leading_dashdash(extra: list[str] | None) -> list[str]:
    if not extra:
        return []
    return extra[1:] if extra[0] == "--" else list(extra)


# ------------------------------------------------------------------ budget
def read_limits() -> tuple[dict | None, str | None]:
    try:
        p = subprocess.Popen(
            ["codex", "-s", "read-only", "-a", "never", "app-server"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
        )
    except FileNotFoundError:
        return None, "codex CLI not on PATH"

    q: queue.Queue[str] = queue.Queue()
    assert p.stdout is not None and p.stdin is not None
    threading.Thread(
        target=lambda: [q.put(line) for line in p.stdout], daemon=True
    ).start()

    def call(req_id: int, method: str, params: dict) -> dict:
        p.stdin.write(json.dumps({"id": req_id, "method": method, "params": params}) + "\n")
        p.stdin.flush()
        end = time.time() + 20
        while time.time() < end:
            try:
                msg = json.loads(q.get(timeout=max(0.05, end - time.time())))
            except queue.Empty:
                break
            except ValueError:
                continue
            if msg.get("id") == req_id:
                return msg
        return {"error": {"message": "timeout waiting for " + method}}

    try:
        r = call(1, "initialize", {"clientInfo": {"name": "codex-astra", "version": "1"}})
        if "error" in r:
            return None, r["error"].get("message")
        p.stdin.write(json.dumps({"method": "initialized"}) + "\n")
        p.stdin.flush()
        r = call(2, "account/rateLimits/read", {"excludeResetCreditDetails": True})
        if "error" in r:
            return None, r["error"].get("message")
        return r.get("result") or {}, None
    finally:
        p.kill()


def classify_limits(res: dict | None, err: str | None, now: float | None = None) -> dict:
    now = now or time.time()
    out: dict = {"tier": "UNKNOWN", "notes": []}
    if res is None:
        out["notes"].append(f"could not read limits: {err}")
        return out
    snap = (res.get("rateLimitsByLimitId") or {}).get("codex") or res.get("rateLimits") or {}
    out["plan"] = snap.get("planType")
    wins: dict[str, dict] = {}
    for slot, default in (("primary", "5h"), ("secondary", "weekly")):
        w = snap.get(slot)
        if not w:
            continue
        name = {300: "5h", 10080: "weekly"}.get(w.get("windowDurationMins"), default)
        wins[name] = w
    hit = bool(snap.get("rateLimitReachedType")) or res.get("ordinaryUsageAllowed") is False
    u5 = (wins.get("5h") or {}).get("usedPercent")
    uw = (wins.get("weekly") or {}).get("usedPercent")
    for name, w in wins.items():
        r = w.get("resetsAt")
        out[name] = {
            "used": w.get("usedPercent"),
            "resets": dt.datetime.fromtimestamp(r).strftime("%a %H:%M") if r else None,
            "resets_in_h": round((r - now) / 3600, 1) if r else None,
        }
    pace = None
    if uw is not None and wins["weekly"].get("resetsAt"):
        left = max(0.0, wins["weekly"]["resetsAt"] - now)
        elapsed = min(1.0, max(0.0, 1 - left / (7 * 86400)))
        pace = round(uw - 100 * elapsed)
        out["weekly_pace"] = pace
        if left / 3600 <= SURPLUS_HOURS and uw <= SURPLUS_MAX_WK:
            out["surplus"] = True
            out["notes"].append(
                f"weekly resets in {left / 3600:.0f}h with {100 - uw}% unused: delegate generously"
            )
    ind = snap.get("individualLimit") or {}
    rem = ind.get("remainingPercent")
    if rem is not None:
        out["spend_remaining"] = rem
    credits = snap.get("credits") or {}

    if (
        hit
        or (u5 is not None and u5 >= RED_5H)
        or (uw is not None and uw >= RED_WK)
        or (rem is not None and rem <= 10)
    ):
        out["tier"] = "RED"
        if hit:
            out["notes"].append("backend reports limit reached / ordinary usage not allowed")
    elif (
        (u5 is not None and u5 >= AMBER_5H)
        or (uw is not None and uw >= AMBER_WK)
        or (pace is not None and pace > AHEAD_OF_PACE and not out.get("surplus"))
        or (rem is not None and rem <= 25)
    ):
        out["tier"] = "AMBER"
    elif wins or rem is not None:
        out["tier"] = "GREEN"
    elif credits.get("unlimited") or credits.get("hasCredits"):
        out["tier"] = "GREEN"
        out["notes"].append(
            f"no fixed windows; credit-based plan (balance {credits.get('balance')})"
        )
    else:
        out["notes"].append("no limit windows or credits reported")
    return out


def format_budget(o: dict) -> str:
    parts = ["CODEX " + o["tier"]]
    for name in ("5h", "weekly"):
        if name in o:
            parts.append(f"{name} {o[name]['used']}% (resets {o[name]['resets']})")
    if "weekly_pace" in o:
        parts.append(f"pace {o['weekly_pace']:+d}")
    if "spend_remaining" in o:
        parts.append(f"spend left {o['spend_remaining']}%")
    return " | ".join(parts) + "".join("\n- " + n for n in o["notes"])


def cmd_budget(_args: argparse.Namespace) -> int:
    res, err = read_limits()
    o = classify_limits(res, err)
    print(format_budget(o))
    print(json.dumps(o))
    return 0


# ------------------------------------------------------------------ exec helpers
def load_meta(label: str) -> tuple[Path, dict]:
    tdir = threads_dir() / validate_label(label)
    mpath = tdir / "meta.json"
    if not mpath.is_file():
        raise SystemExit(f"codex-astra: unknown thread label {label!r} ({mpath} not found)")
    return tdir, json.loads(mpath.read_text(encoding="utf-8"))


def execute_turn(
    *,
    cmd: list[str],
    prompt_text: str,
    workdir: Path,
    tdir: Path,
    turn_num: int,
) -> tuple[int, int, str | None, dict, int, Path, Path, Path]:
    tdir.mkdir(parents=True, exist_ok=True)
    stem = f"turn-{turn_num:02d}"
    prompt_path = tdir / f"{stem}.prompt.md"
    reply_path = tdir / f"{stem}.md"
    events_path = tdir / f"{stem}.events.jsonl"
    stderr_path = tdir / f"{stem}.stderr"

    prompt_path.write_text(prompt_text, encoding="utf-8")
    start = time.time()
    with events_path.open("w", encoding="utf-8") as ev_fh, stderr_path.open(
        "w", encoding="utf-8"
    ) as err_fh:
        proc = subprocess.run(
            cmd,
            input=prompt_text,
            text=True,
            stdout=ev_fh,
            stderr=err_fh,
            cwd=str(workdir),
            env=build_subagent_env(),
        )
    wall_s = int(round(time.time() - start))
    tid, usage, error_events = parse_events(events_path)
    return proc.returncode, wall_s, tid, usage, error_events, reply_path, events_path, stderr_path


# ------------------------------------------------------------------ run
def cmd_run(args: argparse.Namespace) -> int:
    label = validate_label(args.label)
    tdir = threads_dir() / label
    if tdir.exists() and not args.force:
        raise SystemExit(
            f"codex-astra: thread {label!r} already exists at {tdir}; pick a new label, use `steer {label}`, or pass --force"
        )
    if tdir.exists() and args.force:
        shutil.rmtree(tdir)

    workdir = Path(args.cd).expanduser().resolve()
    if not workdir.is_dir():
        raise SystemExit(f"codex-astra: working directory does not exist: {workdir}")

    prompt_text = read_prompt(args.prompt_file, args.message)
    sandbox = "read-only" if args.read_only else "workspace-write"
    dry = not args.no_dry
    extra = strip_leading_dashdash(args.extra)

    reply_path = tdir / "turn-01.md"
    cmd = [
        "codex", "exec",
        "--skip-git-repo-check",
        "-m", args.model,
        "-c", f'model_reasoning_effort="{args.effort}"',
        "-s", sandbox,
        "-C", str(workdir),
    ]
    if dry:
        cmd.extend(DRY_FLAGS)
    cmd.extend(approval_flags(sandbox))
    if args.net:
        cmd.extend(["-c", "sandbox_workspace_write.network_access=true"])
    if args.worktree:
        cmd.append("--worktree")
    cmd.extend(extra)
    cmd.extend(["--json", "-o", str(reply_path), "-"])

    rc, wall_s, tid, usage, error_events, reply_path, events_path, stderr_path = execute_turn(
        cmd=cmd,
        prompt_text=prompt_text,
        workdir=workdir,
        tdir=tdir,
        turn_num=1,
    )

    turn_record = {
        "turn": 1,
        "action": "run",
        "timestamp": now_iso(),
        "model": args.model,
        "effort": args.effort,
        "exit": rc,
        "wall_s": wall_s,
        "usage": usage,
        "error_events": error_events,
        "reply": str(reply_path),
        "events": str(events_path),
        "stderr": str(stderr_path),
    }
    meta = {
        "version": VERSION,
        "label": label,
        "role": args.role,
        "thread_id": tid,
        "model": args.model,
        "effort": args.effort,
        "workdir": str(workdir),
        "sandbox": sandbox,
        "net": bool(args.net),
        "dry": dry,
        "created_at": now_iso(),
        "updated_at": now_iso(),
        "turns": [turn_record],
    }
    atomic_write_json(tdir / "meta.json", meta)

    print(
        json.dumps(
            {
                "label": label,
                "role": args.role,
                "turn": 1,
                "exit": rc,
                "wall_s": wall_s,
                "thread_id": tid,
                "model": args.model,
                "effort": args.effort,
                "workdir": str(workdir),
                "sandbox": sandbox,
                "usage": usage,
                "error_events": error_events,
                "reply": str(reply_path),
                "stderr": str(stderr_path),
            }
        )
    )
    return rc


# ------------------------------------------------------------------ steer
def cmd_steer(args: argparse.Namespace) -> int:
    raw_target = args.label
    if UUID_RE.match(raw_target):
        tid = raw_target
        label = args.save_as or f"uuid-{tid[:8]}"
        tdir = threads_dir() / validate_label(label)
        meta = (
            json.loads((tdir / "meta.json").read_text(encoding="utf-8"))
            if (tdir / "meta.json").is_file()
            else {
                "version": VERSION,
                "label": label,
                "role": args.role or "main",
                "thread_id": tid,
                "model": args.model or DEFAULT_MODEL,
                "effort": args.effort or DEFAULT_EFFORT,
                "workdir": str(Path(args.cd or os.getcwd()).expanduser().resolve()),
                "sandbox": "read-only" if args.read_only else "workspace-write",
                "net": bool(args.net),
                "dry": not args.no_dry,
                "created_at": now_iso(),
                "turns": [],
            }
        )
    else:
        tdir, meta = load_meta(raw_target)
        label = meta["label"]
        tid = meta.get("thread_id")
        if not tid:
            raise SystemExit(
                f"codex-astra: thread {label!r} has no recorded thread_id (did turn 1 fail before starting?)"
            )

    model = args.model or meta.get("model") or DEFAULT_MODEL
    effort = args.effort or meta.get("effort") or DEFAULT_EFFORT
    workdir = Path(args.cd or meta["workdir"]).expanduser().resolve()
    if not workdir.is_dir():
        raise SystemExit(f"codex-astra: working directory does not exist: {workdir}")
    sandbox = "read-only" if args.read_only else meta.get("sandbox", "workspace-write")
    net = bool(args.net or meta.get("net"))
    dry = False if args.no_dry else bool(meta.get("dry", True))
    extra = strip_leading_dashdash(args.extra)

    prompt_text = read_prompt(args.prompt_file, args.message)
    turn_num = len(meta.get("turns", [])) + 1
    reply_path = tdir / f"turn-{turn_num:02d}.md"

    cmd = [
        "codex", "exec", "resume",
        "--skip-git-repo-check",
        "-m", model,
        "-c", f'model_reasoning_effort="{effort}"',
        "-c", f'sandbox_mode="{sandbox}"',
    ]
    if dry:
        cmd.extend(DRY_FLAGS)
    cmd.extend(approval_flags(sandbox))
    if net:
        cmd.extend(["-c", "sandbox_workspace_write.network_access=true"])
    cmd.extend(extra)
    cmd.extend(["--json", "-o", str(reply_path), tid, "-"])

    rc, wall_s, ret_tid, usage, error_events, reply_path, events_path, stderr_path = execute_turn(
        cmd=cmd,
        prompt_text=prompt_text,
        workdir=workdir,
        tdir=tdir,
        turn_num=turn_num,
    )

    turn_record = {
        "turn": turn_num,
        "action": "steer",
        "timestamp": now_iso(),
        "model": model,
        "effort": effort,
        "exit": rc,
        "wall_s": wall_s,
        "usage": usage,
        "error_events": error_events,
        "reply": str(reply_path),
        "events": str(events_path),
        "stderr": str(stderr_path),
    }
    meta["thread_id"] = ret_tid or tid
    meta["model"] = model
    meta["effort"] = effort
    meta["workdir"] = str(workdir)
    meta["sandbox"] = sandbox
    meta["net"] = net
    meta["updated_at"] = now_iso()
    meta.setdefault("turns", []).append(turn_record)
    atomic_write_json(tdir / "meta.json", meta)

    print(
        json.dumps(
            {
                "label": label,
                "role": meta.get("role", "main"),
                "turn": turn_num,
                "exit": rc,
                "wall_s": wall_s,
                "thread_id": meta["thread_id"],
                "model": model,
                "effort": effort,
                "workdir": str(workdir),
                "sandbox": sandbox,
                "usage": usage,
                "error_events": error_events,
                "reply": str(reply_path),
                "stderr": str(stderr_path),
            }
        )
    )
    return rc


# ------------------------------------------------------------------ fork
def cmd_fork(args: argparse.Namespace) -> int:
    src_raw = args.source
    if UUID_RE.match(src_raw):
        src_tid = src_raw
        src_meta: dict = {}
    else:
        _, src_meta = load_meta(src_raw)
        src_tid = src_meta.get("thread_id")
        if not src_tid:
            raise SystemExit(f"codex-astra: source thread {src_raw!r} has no thread_id")

    new_label = validate_label(args.new_label)
    tdir = threads_dir() / new_label
    if tdir.exists() and not args.force:
        raise SystemExit(
            f"codex-astra: target thread {new_label!r} already exists at {tdir}; pick another label or pass --force"
        )
    if tdir.exists() and args.force:
        shutil.rmtree(tdir)

    model = args.model or src_meta.get("model") or DEFAULT_MODEL
    effort = args.effort or src_meta.get("effort") or DEFAULT_EFFORT
    workdir = Path(args.cd or src_meta.get("workdir") or os.getcwd()).expanduser().resolve()
    if not workdir.is_dir():
        raise SystemExit(f"codex-astra: working directory does not exist: {workdir}")
    sandbox = "read-only" if args.read_only else src_meta.get("sandbox", "workspace-write")
    net = bool(args.net or src_meta.get("net"))
    dry = False if args.no_dry else bool(src_meta.get("dry", True))
    extra = strip_leading_dashdash(args.extra)

    prompt_text = read_prompt(args.prompt_file, args.message)
    reply_path = tdir / "turn-01.md"

    cmd = [
        "codex", "exec", "fork",
        "--skip-git-repo-check",
        "-m", model,
        "-c", f'model_reasoning_effort="{effort}"',
        "-c", f'sandbox_mode="{sandbox}"',
    ]
    if dry:
        cmd.extend(DRY_FLAGS)
    cmd.extend(approval_flags(sandbox))
    if net:
        cmd.extend(["-c", "sandbox_workspace_write.network_access=true"])
    if args.worktree:
        cmd.append("--worktree")
    cmd.extend(extra)
    cmd.extend(["--json", "-o", str(reply_path), src_tid, "-"])

    rc, wall_s, new_tid, usage, error_events, reply_path, events_path, stderr_path = execute_turn(
        cmd=cmd,
        prompt_text=prompt_text,
        workdir=workdir,
        tdir=tdir,
        turn_num=1,
    )

    turn_record = {
        "turn": 1,
        "action": "fork",
        "timestamp": now_iso(),
        "model": model,
        "effort": effort,
        "exit": rc,
        "wall_s": wall_s,
        "usage": usage,
        "error_events": error_events,
        "reply": str(reply_path),
        "events": str(events_path),
        "stderr": str(stderr_path),
    }
    meta = {
        "version": VERSION,
        "label": new_label,
        "role": args.role,
        "forked_from": src_raw,
        "forked_from_thread_id": src_tid,
        "thread_id": new_tid,
        "model": model,
        "effort": effort,
        "workdir": str(workdir),
        "sandbox": sandbox,
        "net": net,
        "dry": dry,
        "created_at": now_iso(),
        "updated_at": now_iso(),
        "turns": [turn_record],
    }
    atomic_write_json(tdir / "meta.json", meta)

    print(
        json.dumps(
            {
                "label": new_label,
                "role": args.role,
                "forked_from": src_raw,
                "turn": 1,
                "exit": rc,
                "wall_s": wall_s,
                "thread_id": new_tid,
                "model": model,
                "effort": effort,
                "workdir": str(workdir),
                "sandbox": sandbox,
                "usage": usage,
                "error_events": error_events,
                "reply": str(reply_path),
                "stderr": str(stderr_path),
            }
        )
    )
    return rc


# ------------------------------------------------------------------ status / read / delete
def cmd_status(args: argparse.Namespace) -> int:
    root = threads_dir()
    if args.label:
        _, meta = load_meta(args.label)
        if args.json:
            print(json.dumps(meta, indent=2))
            return 0
        print(
            f"{meta['label']} [{meta.get('role', 'main')}]  model={meta.get('model')} "
            f"effort={meta.get('effort')}  sandbox={meta.get('sandbox')}  thread_id={meta.get('thread_id')}"
        )
        print(f"  workdir: {meta.get('workdir')}")
        if meta.get("forked_from"):
            print(f"  forked_from: {meta['forked_from']} ({meta.get('forked_from_thread_id')})")
        for t in meta.get("turns", []):
            u = t.get("usage") or {}
            toks = f"in={u.get('input_tokens', 0)} (cached={u.get('cached_input_tokens', 0)}) out={u.get('output_tokens', 0)}"
            print(
                f"  turn {t['turn']:02d} ({t.get('action')}) exit={t.get('exit')} "
                f"wall={t.get('wall_s')}s errs={t.get('error_events', 0)} {toks} -> {t.get('reply')}"
            )
        return 0

    rows = []
    if root.is_dir():
        for d in sorted(root.iterdir()):
            mpath = d / "meta.json"
            if not mpath.is_file():
                continue
            try:
                m = json.loads(mpath.read_text(encoding="utf-8"))
            except ValueError:
                continue
            turns = m.get("turns") or []
            last = turns[-1] if turns else {}
            rows.append(
                {
                    "label": m.get("label", d.name),
                    "role": m.get("role", "main"),
                    "model": m.get("model"),
                    "effort": m.get("effort"),
                    "turns": len(turns),
                    "last_exit": last.get("exit"),
                    "last_wall_s": last.get("wall_s"),
                    "thread_id": m.get("thread_id"),
                    "workdir": m.get("workdir"),
                    "reply": last.get("reply"),
                    "updated_at": m.get("updated_at"),
                }
            )
    if args.json:
        print(json.dumps(rows, indent=2))
        return 0
    if not rows:
        print("(no tracked codex-astra threads)")
        return 0
    print(f"{'LABEL':<28} {'ROLE':<10} {'MODEL':<14} {'TURNS':<5} {'EXIT':<4} {'WALL':<6} {'WORKDIR'}")
    for r in rows:
        print(
            f"{str(r['label']):<28} {str(r['role']):<10} {str(r['model']):<14} "
            f"{str(r['turns']):<5} {str(r['last_exit']):<4} {str(r['last_wall_s']) + 's':<6} {r['workdir']}"
        )
    return 0


def cmd_read(args: argparse.Namespace) -> int:
    _, meta = load_meta(args.label)
    turns = meta.get("turns") or []
    if not turns:
        raise SystemExit(f"codex-astra: thread {args.label!r} has no turns")
    if args.turn is not None:
        matches = [t for t in turns if t.get("turn") == args.turn]
        if not matches:
            raise SystemExit(f"codex-astra: turn {args.turn} not found for {args.label!r}")
        reply_path = Path(matches[0]["reply"])
    else:
        reply_path = Path(turns[-1]["reply"])
    if not reply_path.is_file():
        raise SystemExit(f"codex-astra: reply file missing: {reply_path}")
    sys.stdout.write(reply_path.read_text(encoding="utf-8", errors="replace"))
    return 0


def cmd_delete(args: argparse.Namespace) -> int:
    tdir = threads_dir() / validate_label(args.label)
    if not tdir.exists():
        raise SystemExit(f"codex-astra: thread {args.label!r} not found")
    shutil.rmtree(tdir)
    print(f"deleted {tdir}")
    return 0


# ------------------------------------------------------------------ CLI
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="codex_astra.py",
        description="Manage headless Codex (GPT-6.3-Astra) subagent threads.",
    )
    p.add_argument("--version", action="version", version=VERSION)
    sub = p.add_subparsers(dest="cmd", required=True)

    pb = sub.add_parser("budget", help="Check live Codex rate limits (zero quota cost)")
    pb.set_defaults(func=cmd_budget)

    pr = sub.add_parser("run", help="Start a new Codex Astra thread")
    pr.add_argument("label", help="Unique thread label (e.g. proj-main-1420)")
    pr.add_argument("--prompt-file", help="Path to prompt markdown file (or - for stdin)")
    pr.add_argument("--message", dest="message", help="Inline prompt text")
    pr.add_argument("-C", "--cd", default=".", help="Working directory for Codex (default: cwd)")
    pr.add_argument("--role", default="main", help="Role tag: main, moonshot, eval, probe, worker")
    pr.add_argument("--model", default=DEFAULT_MODEL, help=f"Model slug (default: {DEFAULT_MODEL})")
    pr.add_argument("--effort", default=DEFAULT_EFFORT, choices=VALID_EFFORTS, help=f"Reasoning effort (default: {DEFAULT_EFFORT})")
    pr.add_argument("--read-only", action="store_true", help="Read-only sandbox with approval_policy=never")
    pr.add_argument("--net", action="store_true", help="Allow network inside workspace-write sandbox")
    pr.add_argument("--worktree", action="store_true", help="Pass --worktree to codex exec")
    pr.add_argument("--no-dry", action="store_true", help="Do not disable Codex plugins/apps/MCP")
    pr.add_argument("--force", action="store_true", help="Overwrite an existing thread label")
    pr.set_defaults(func=cmd_run)

    ps = sub.add_parser("steer", help="Resume and steer an existing Codex thread")
    ps.add_argument("label", help="Tracked thread label or raw thread UUID")
    ps.add_argument("--prompt-file", help="Path to steering prompt file (or - for stdin)")
    ps.add_argument("--message", dest="message", help="Inline steering message")
    ps.add_argument("-C", "--cd", help="Override working directory")
    ps.add_argument("--role", help="Role tag (only used when steering a raw UUID)")
    ps.add_argument("--save-as", help="Label to save under when steering a raw UUID")
    ps.add_argument("--model", help="Override model slug")
    ps.add_argument("--effort", choices=VALID_EFFORTS, help="Override reasoning effort")
    ps.add_argument("--read-only", action="store_true", help="Force read-only sandbox for this turn")
    ps.add_argument("--net", action="store_true", help="Allow network inside sandbox")
    ps.add_argument("--no-dry", action="store_true", help="Do not pass drymode flags")
    ps.set_defaults(func=cmd_steer)

    pf = sub.add_parser("fork", help="Fork an existing thread into a new named thread (e.g. moonshot)")
    pf.add_argument("source", help="Source thread label or raw thread UUID")
    pf.add_argument("new_label", help="Unique label for the forked thread")
    pf.add_argument("--prompt-file", help="Path to initial prompt file for the forked thread")
    pf.add_argument("--message", dest="message", help="Inline initial prompt for the forked thread")
    pf.add_argument("-C", "--cd", help="Working directory for the forked thread (use a separate worktree if writable!)")
    pf.add_argument("--role", default="moonshot", help="Role tag for the forked thread (default: moonshot)")
    pf.add_argument("--model", help="Override model slug")
    pf.add_argument("--effort", choices=VALID_EFFORTS, help="Override reasoning effort")
    pf.add_argument("--read-only", action="store_true", help="Read-only sandbox with approval_policy=never")
    pf.add_argument("--net", action="store_true", help="Allow network inside sandbox")
    pf.add_argument("--worktree", action="store_true", help="Pass --worktree to codex exec fork")
    pf.add_argument("--no-dry", action="store_true", help="Do not pass drymode flags")
    pf.add_argument("--force", action="store_true", help="Overwrite target label if it exists")
    pf.set_defaults(func=cmd_fork)

    pst = sub.add_parser("status", help="List tracked threads or inspect one thread")
    pst.add_argument("label", nargs="?", help="Optional thread label for detailed turn log")
    pst.add_argument("--json", action="store_true", help="Output JSON")
    pst.set_defaults(func=cmd_status)

    prd = sub.add_parser("read", help="Print a thread's reply markdown")
    prd.add_argument("label", help="Tracked thread label")
    prd.add_argument("--turn", type=int, help="Turn number (default: latest)")
    prd.set_defaults(func=cmd_read)

    pdl = sub.add_parser("delete", help="Delete local tracking metadata for a label")
    pdl.add_argument("label", help="Tracked thread label")
    pdl.set_defaults(func=cmd_delete)

    return p


def main() -> int:
    argv = sys.argv[1:]
    if "--" in argv:
        idx = argv.index("--")
        cli_argv, extra = argv[:idx], argv[idx + 1 :]
    else:
        cli_argv, extra = argv, []
    parser = build_parser()
    args = parser.parse_args(cli_argv)
    args.extra = extra
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
