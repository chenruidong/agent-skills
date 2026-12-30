#!/usr/bin/env python3
"""Install the user-level agent skills kit on this Mac, or report what installing would change.

    install.sh                     status: what is installed, what differs, what --apply would do
    install.sh --apply             install missing skills and missing wiring; leave differing copies alone
    install.sh --apply --replace thread-handoff [--replace ...|all]
                                   also replace those skills' differing copies (old copy moved to
                                   ~/.agents/skills-backup/<name>.bak-<ts>)
    install.sh --only hpc ...     restrict to some skills
    install.sh --apply --link      make ~/.agents/skills/<name> a symlink to this kit's skills/<name> (live:
                                   edits here reach this Mac at once); combine with --replace for a differing copy
    install.sh stage [name ...]    refresh this kit FROM this Mac's installed skills (run on the Mac
                                   whose copy is the good one; then --apply on the other Mac)
    install.sh --retire NAME [--apply]
                                   uninstall only that retired skill (see RETIRED): its hooks and
                                   Antigravity plugin first, then its folder and discovery links
    install.sh audit-mcp           read-only hygiene audit of MCP configs, hook timeouts, and duplicate
                                   skill roots across Claude Code, Codex, and Antigravity

Layout it installs (the same on every Mac):
    ~/.agents/skills/<name>/            the skill (Codex reads it here)
    ~/.claude/skills/<name>, ~/.codex/skills/<name>   symlinks to it
plus per-skill wiring, each added only if absent:
    thread-handoff  always-on rule block in ~/.claude/CLAUDE.md and ~/.codex/AGENTS.md;
                    UserPromptSubmit + Stop hooks in ~/.claude/settings.json and ~/.codex/hooks.json;
                    ".threads/" in the global git excludes file
    daily-log       <Dropbox>/agent-daily-log/config.json via `daily_log.py init` if missing
    cluster-jobs   its hooks via `cluster_jobs.py install-hooks [--codex]`; eng-lanes.sh sourced in ~/.zshrc
    hpc            the HPC cluster ssh lanes (hpc, eng, eng-tun, eng-bulk) appended to ~/.ssh/config
Never installed: the cluster-jobs launchd poller and the daily-log hourly schedule -- exactly one Mac
runs each (see those skills' SKILL.md), so turning one on is a deliberate, separate step.
Every config file edited is first copied to <file>.bak-<timestamp>.
"""
from __future__ import annotations

import argparse
import datetime
import filecmp
import json
import os
import re
import shlex
import shutil
import base64
import subprocess
import sys
from pathlib import Path

KIT = Path(__file__).resolve().parent
HOME = Path(os.environ.get("KIT_HOME", str(Path.home())))  # KIT_HOME: test against a scratch home
AGENTS = HOME / ".agents/skills"
SKILL_BACKUPS = HOME / ".agents/skills-backup"
LINK_DIRS = {
    "claude": HOME / ".claude/skills",
    "codex": HOME / ".codex/skills",
    "antigravity": HOME / ".gemini/config/skills",
}
AGY_PLUGINS = HOME / ".gemini/config/plugins"
IGNORE = {"__pycache__", ".pytest_cache", ".DS_Store"}

SKILLS = {
    "thread-handoff": ["thread-rule", "thread-hooks", "gitignore-threads"],
    "daily-log": ["daily-log-config"],
    "propagate": [],
    "git-author-cleanup": [],
    "local-app-troubleshoot": ["local-app-diagnostics"],
    "apps-dashboard": [],
    "update-apps": [],
    "temporary-tailnet-preview": [],
    "reproduce-result": [],
    "codex-subagent": [],
    "iphone-tailnet": [],
}
# Skills linked for only some Claude/Codex agents (default: claude + codex).
AGENTS_FOR = {
    "codex-subagent": ("antigravity",),
    "iphone-tailnet": ("antigravity",),
}
# Antigravity is strictly OPT-IN (default-deny for unlisted or future skills).
ANTIGRAVITY_SKILLS = {
    "thread-handoff",
    "daily-log",
    "propagate",
    "git-author-cleanup",
    "local-app-troubleshoot",
    "apps-dashboard",
    "update-apps",
    "temporary-tailnet-preview",
    "reproduce-result",
    "codex-subagent",
    "iphone-tailnet",
}


def agents_for(name):
    base = tuple(AGENTS_FOR.get(name, ("claude", "codex")))
    if name in ANTIGRAVITY_SKILLS and "antigravity" not in base:
        return base + ("antigravity",)
    return base
# Skills to remove wherever they are found; --apply moves them to SKILL_BACKUPS.
RETIRED = {
    "principle-prove-it-works": "ablated 2026-12-30: 0 real invocations and 0% lift on frontier models",
    "principle-model-the-domain": "ablated 2026-12-30: 0 real invocations and redundant with frontier models",
    "principle-separate-before-serializing-shared-state": "ablated 2026-12-30: 0 real invocations and 0% architectural lift",
    "blast-radius": "ablated 2026-12-30: 0% lift on frontier models (ablated runs faster with equal recall)",
    "socratic-tutor": "ablated 2026-12-30: 0 real user invocations; frontier models do Socratic tutoring natively",
}

MARK_BEGIN = "<!-- thread-handoff:begin (managed by thread-handoff-kit/install.sh; edits inside are overwritten) -->"
MARK_END = "<!-- thread-handoff:end -->"
CLAUDE_MD = HOME / ".claude/CLAUDE.md"
CODEX_MD = HOME / ".codex/AGENTS.md"
CLAUDE_SETTINGS = HOME / ".claude/settings.json"
CODEX_HOOKS = HOME / ".codex/hooks.json"
ZSHRC = HOME / ".zshrc"
SSH_CONFIG = HOME / ".ssh/config"
ENG_ALIASES = ("hpc", "eng", "eng-tun", "eng-bulk")

TS = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")


# ---------------------------------------------------------------- helpers
def backup(p: Path):
    if p.exists():
        shutil.copy2(p, p.with_name(f"{p.name}.bak-{TS}"))


def files(d: Path):
    out = {}
    for root, dirs, fs in os.walk(d):
        dirs[:] = [x for x in dirs if x not in IGNORE]
        for f in fs:
            if f not in IGNORE and not f.endswith(".pyc"):
                full = Path(root) / f
                out[str(full.relative_to(d))] = full
    return out


def tree_diff(a: Path, b: Path):
    """Relative paths that differ between two skill folders ([] = identical)."""
    fa, fb = files(a), files(b)
    diff = sorted(set(fa) ^ set(fb))
    diff += sorted(k for k in set(fa) & set(fb) if not filecmp.cmp(fa[k], fb[k], shallow=False))
    return diff


def newest(d: Path):
    ts = [p.stat().st_mtime for p in files(d).values()]
    return datetime.datetime.fromtimestamp(max(ts)).strftime("%Y-%m-%d %H:%M") if ts else "-"


def version(d: Path):
    m = re.search(r'^\s*version:\s*"?([^"\n]+)"?', (d / "SKILL.md").read_text(encoding="utf-8-sig"), re.M) if (d / "SKILL.md").exists() else None
    return m.group(1) if m else None


def copy_tree(src: Path, dst: Path):
    tmp = dst.with_name(dst.name + ".tmp-kit")
    shutil.rmtree(tmp, ignore_errors=True)
    shutil.copytree(src, tmp, ignore=shutil.ignore_patterns(*IGNORE, "*.pyc"))
    if dst.exists() or dst.is_symlink():
        if dst.is_symlink():
            dst.unlink()
        else:
            # Outside the skills dir: agents would load a backup there as a duplicate skill.
            SKILL_BACKUPS.mkdir(parents=True, exist_ok=True)
            dst.rename(SKILL_BACKUPS / f"{dst.name}.bak-{TS}")
    tmp.rename(dst)
    for s in (dst / "scripts").glob("*.py") if (dst / "scripts").is_dir() else []:
        s.chmod(s.stat().st_mode | 0o111)


def is_linked(name):
    p = AGENTS / name
    return p.is_symlink() and p.resolve() == (KIT / "skills" / name).resolve()


def link_tree(name):
    """~/.agents/skills/<name> -> KIT/skills/<name>; a real folder there is moved to SKILL_BACKUPS first."""
    src, dst = KIT / "skills" / name, AGENTS / name
    if dst.is_symlink():
        dst.unlink()
    elif dst.exists():
        SKILL_BACKUPS.mkdir(parents=True, exist_ok=True)
        dst.rename(SKILL_BACKUPS / f"{dst.name}.bak-{TS}")
    directory_link(src, dst)
    # Python writes __pycache__ next to imported scripts; keep those per-Mac files out of Dropbox.
    for sub in ("scripts", "tests"):
        if (src / sub).is_dir():
            cache = src / sub / "__pycache__"
            cache.mkdir(exist_ok=True)
            if sys.platform == "darwin":
                subprocess.run(["xattr", "-w", "com.dropbox.ignored", "1", str(cache)], capture_output=True)


def directory_link(src: Path, dst: Path):
    """Directory junctions need no Developer Mode/admin privilege on Windows."""
    if os.name == "nt":
        import _winapi
        _winapi.CreateJunction(str(src.resolve()), str(dst))
    else:
        dst.symlink_to(src)


def atomic_write_text(path: Path, text: str):
    """Write atomically in place (never rmtree an active Antigravity plugin dir)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp-{os.getpid()}")
    tmp.write_text(text, encoding="utf-8")
    os.replace(str(tmp), str(path))


def agy_plugin_manifest(name: str, description: str) -> str:
    return json.dumps({"name": name, "description": description}, indent=2) + "\n"


def check_agy_plugin_file(path: Path, expected: str, label: str):
    if not path.exists():
        return ("missing", f"{path}: missing {label}")
    try:
        have = path.read_text(encoding="utf-8-sig")
    except OSError:
        return ("manual", f"{path}: unreadable; left alone")
    return ("ok", str(path)) if have == expected else ("differs", f"{path}: {label} differs from kit")


def check_agy_plugin_hooks(plugin_name: str, needle: str):
    p = AGY_PLUGINS / plugin_name / "hooks.json"
    if not p.exists():
        return ("missing", f"{p}: no {needle} hook")
    try:
        d = read_json(p)
    except ValueError:
        return ("manual", f"{p}: not valid JSON; fix by hand")
    cmds = []
    for spec in (d.values() if isinstance(d, dict) else []):
        if not isinstance(spec, dict):
            continue
        for ev_val in spec.values():
            if not isinstance(ev_val, list):
                continue
            for item in ev_val:
                if not isinstance(item, dict):
                    continue
                if "command" in item:
                    cmds.append(item.get("command", ""))
                for h in item.get("hooks", []) if isinstance(item.get("hooks"), list) else []:
                    if isinstance(h, dict) and "command" in h:
                        cmds.append(h.get("command", ""))
    return ("ok", str(p)) if any(needle in c for c in cmds) else ("missing", f"{p}: no {needle} hook")


def thread_hook_fragment(frag, windows=None):
    # Parse first, then substitute strings: backslashes never enter raw JSON.
    if windows is None:
        windows = os.name == "nt"
    cfg = json.loads((KIT / "wiring" / frag).read_text(encoding="utf-8-sig"))
    script = (AGENTS / "thread-handoff/scripts/thread_hook.py").as_posix()
    python = Path(sys.executable).as_posix()
    if windows:
        # PowerShell invocation is valid from both cmd and Git Bash; no $HOME expansion.
        q = lambda value: "'" + value.replace("'", "''") + "'"
        body = "$OutputEncoding = New-Object System.Text.UTF8Encoding; $raw = [Console]::In.ReadToEnd(); $raw | & " + q(python) + " " + q(script) + "; exit $LASTEXITCODE"
        command = 'powershell.exe -NoProfile -EncodedCommand ' + base64.b64encode(body.encode('utf-16le')).decode()
    else:
        command = '"' + python + '" "$HOME/.agents/skills/thread-handoff/scripts/thread_hook.py"'
    if frag == "antigravity.hooks.json":
        for spec in cfg.values():
            if not isinstance(spec, dict):
                continue
            for handlers in spec.values():
                if not isinstance(handlers, list):
                    continue
                for hook in handlers:
                    if isinstance(hook, dict) and "command" in hook:
                        hook["command"] = command
        return cfg
    for groups in cfg["hooks"].values():
        for group in groups:
            for hook in group["hooks"]:
                hook["command"] = command
                if windows and frag == "claude-code.hooks.json":
                    hook["command"] = python
                    hook["args"] = [script]
                if windows and frag == "codex.hooks.json":
                    hook["commandWindows"] = command
    return cfg


def read_json(p: Path):
    if not p.exists() or not p.read_text(encoding="utf-8-sig").strip():
        return {}
    return json.loads(p.read_text(encoding="utf-8-sig"))


def hook_commands(p: Path):
    try:
        d = read_json(p)
    except ValueError:
        return None
    commands = [h.get("command", "") + " " + " ".join(h.get("args", [])) for groups in (d.get("hooks") or {}).values() if isinstance(groups, list)
                for g in groups if isinstance(g, dict) for h in g.get("hooks", []) if isinstance(h, dict)]
    # Recognize our Windows encoded command on reruns, preventing duplicate hooks.
    for command in list(commands):
        match = re.search(r"(?i)-EncodedCommand\s+(\S+)", command)
        if match:
            try:
                commands.append(base64.b64decode(match.group(1)).decode("utf-16le"))
            except (ValueError, UnicodeError):
                pass
    return commands


def global_excludes():
    r = subprocess.run(["git", "config", "--global", "--get", "core.excludesFile"], capture_output=True, text=True)
    f = r.stdout.strip() or str(Path(os.environ.get("XDG_CONFIG_HOME", HOME / ".config")) / "git/ignore")
    return Path(os.path.expanduser(f))


def dropbox_root():
    try:
        candidates = [HOME / ".dropbox/info.json"]
        if os.environ.get("LOCALAPPDATA"):
            candidates.append(Path(os.environ["LOCALAPPDATA"]) / "Dropbox/info.json")
        for candidate in candidates:
            if candidate.exists():
                info = json.loads(candidate.read_text(encoding="utf-8"))
                entry = info.get("business") or info.get("personal")
                if entry:
                    return Path(entry["path"])
        return None
    except Exception:
        return None


def ssh_hosts():
    if not SSH_CONFIG.exists():
        return set()
    names = set()
    for line in SSH_CONFIG.read_text(encoding="utf-8-sig").splitlines():
        m = re.match(r"\s*Host\s+(.+)", line, re.I)
        if m:
            names.update(m.group(1).split())
    return names


# ---------------------------------------------------------------- wiring
# Each wiring item: check() -> (state, detail) with state in ok/missing/differs/manual;
# apply(replace) performs the change and returns a line of what it did.
def _rule_block(p: Path):
    if not p.exists():
        return None, False
    t = p.read_text(encoding="utf-8-sig")
    m = re.search(re.escape(MARK_BEGIN) + r"\n(.*?)\n" + re.escape(MARK_END), t, re.S)
    return (m.group(1).strip("\n") if m else None), ("## Thread handoff (always on)" in t)


def check_thread_rule():
    rule = (KIT / "wiring/thread-handoff-rule.md").read_text(encoding="utf-8-sig").strip("\n")
    states = []
    for p in (CLAUDE_MD, CODEX_MD):
        block, heading = _rule_block(p)
        if block is None:
            states.append(("manual", f"{p}: rule present without kit markers; left alone") if heading
                          else ("missing", f"{p}: no rule block"))
        else:
            states.append(("ok", f"{p}") if block == rule else ("differs", f"{p}: block differs from kit"))
    if "thread-handoff" in ANTIGRAVITY_SKILLS:
        agy_rule = AGY_PLUGINS / "thread-handoff/rules/AGENTS.md"
        states.append(check_agy_plugin_file(agy_rule, rule + "\n", "Antigravity plugin rule"))
    return states


def apply_thread_rule(replace):
    rule = (KIT / "wiring/thread-handoff-rule.md").read_text(encoding="utf-8-sig").strip("\n")
    out = []
    states = check_thread_rule()
    for (state, _), p in zip(states[:2], (CLAUDE_MD, CODEX_MD)):
        if state == "ok" or state == "manual" or (state == "differs" and not replace):
            continue
        old = p.read_text(encoding="utf-8-sig") if p.exists() else ""
        stripped = re.sub(re.escape(MARK_BEGIN) + r".*?" + re.escape(MARK_END) + r"\n?", "", old, flags=re.S).rstrip("\n")
        block = f"{MARK_BEGIN}\n{rule}\n{MARK_END}\n"
        backup(p)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text((stripped + "\n\n" + block) if stripped else block, encoding="utf-8")
        out.append(f"wrote rule block into {p}")
    if "thread-handoff" in ANTIGRAVITY_SKILLS and len(states) > 2:
        state = states[2][0]
        if state == "missing" or (state == "differs" and replace):
            pdir = AGY_PLUGINS / "thread-handoff"
            manifest = agy_plugin_manifest("thread-handoff", "Append-only thread handoff rules and lifecycle hooks")
            if not (pdir / "plugin.json").exists():
                atomic_write_text(pdir / "plugin.json", manifest)
            atomic_write_text(pdir / "rules/AGENTS.md", rule + "\n")
            out.append(f"wrote Antigravity plugin rule into {pdir / 'rules/AGENTS.md'}")
    return out


def check_hooks(needle, targets):
    states = []
    for p in targets:
        cmds = hook_commands(p)
        if cmds is None:
            states.append(("manual", f"{p}: not valid JSON; fix by hand"))
        elif any(needle in c for c in cmds):
            states.append(("ok", str(p)))
        else:
            states.append(("missing", f"{p}: no {needle} hook"))
    return states


def check_thread_hooks():
    states = check_hooks("thread-handoff/scripts/thread_hook.py", (CLAUDE_SETTINGS, CODEX_HOOKS))
    if "thread-handoff" in ANTIGRAVITY_SKILLS:
        states.append(check_agy_plugin_hooks("thread-handoff", "thread-handoff/scripts/thread_hook.py"))
    return states


def apply_thread_hooks(replace):
    out = []
    states = check_thread_hooks()
    for (state, _), p, frag in zip(states[:2], (CLAUDE_SETTINGS, CODEX_HOOKS),
                                   ("claude-code.hooks.json", "codex.hooks.json")):
        if state != "missing":
            continue
        cfg = read_json(p)
        f = thread_hook_fragment(frag)
        hooks = cfg.setdefault("hooks", {})
        for event, groups in f["hooks"].items():
            hooks.setdefault(event, []).extend(groups)
        if "description" in f and p.name == "hooks.json":
            cfg.setdefault("description", f["description"])
        backup(p)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
        out.append(f"added thread-handoff hooks to {p} (python {sys.executable})")
    if "thread-handoff" in ANTIGRAVITY_SKILLS and len(states) > 2:
        state = states[2][0]
        if state == "missing" or (state == "differs" and replace):
            pdir = AGY_PLUGINS / "thread-handoff"
            manifest = agy_plugin_manifest("thread-handoff", "Append-only thread handoff rules and lifecycle hooks")
            if not (pdir / "plugin.json").exists():
                atomic_write_text(pdir / "plugin.json", manifest)
            cfg = thread_hook_fragment("antigravity.hooks.json")
            atomic_write_text(pdir / "hooks.json", json.dumps(cfg, indent=2) + "\n")
            out.append(f"wrote Antigravity thread-handoff plugin hooks to {pdir / 'hooks.json'} (python {sys.executable})")
    return out


def check_gitignore():
    f = global_excludes()
    # v2: `.threads` is a link in each clone; ".threads/" only matches directories, so require ".threads"
    if f.exists() and any(l.strip() == ".threads" for l in f.read_text(encoding="utf-8-sig").splitlines()):
        return [("ok", f"{f} lists .threads")]
    return [("missing", f"{f}: .threads (link or directory) not ignored globally")]


def apply_gitignore(replace):
    if check_gitignore()[0][0] == "ok":
        return []
    f = global_excludes()
    f.parent.mkdir(parents=True, exist_ok=True)
    old = f.read_text(encoding="utf-8-sig") if f.exists() else ""
    f.write_text(old + ("" if not old or old.endswith("\n") else "\n") + ".threads\n", encoding="utf-8")
    return [f"appended .threads to {f}"]


def check_daily_log():
    root = dropbox_root()
    if root is None and not os.environ.get("DAILY_LOG_DIR"):
        return [("manual", "Dropbox not detected (~/.dropbox/info.json); set DAILY_LOG_DIR, then daily_log.py init")]
    cfg = Path(os.environ.get("DAILY_LOG_DIR") or root / "agent-daily-log") / "config.json"
    return [("ok", f"{cfg}")] if cfg.exists() else [("missing", f"{cfg} missing (Dropbox not synced yet?)")]


def apply_daily_log(replace):
    if check_daily_log()[0][0] != "missing":
        return []
    r = subprocess.run([sys.executable, str(AGENTS / "daily-log/scripts/daily_log.py"), "init"], capture_output=True, text=True)
    return [f"daily_log.py init: {(r.stdout or r.stderr).strip().splitlines()[0] if (r.stdout or r.stderr) else r.returncode}"]


def check_cluster_hooks():
    states = check_hooks("cluster_hook.py", (CLAUDE_SETTINGS, CODEX_HOOKS))
    if "cluster-jobs" in ANTIGRAVITY_SKILLS:
        states.append(check_agy_plugin_hooks("cluster-jobs", "cluster_hook.py"))
    return states


def apply_cluster_hooks(replace):
    out = []
    states = check_cluster_hooks()
    for (state, _), codex in zip(states[:2], (False, True)):
        if state != "missing":
            continue
        cmd = [sys.executable, str(AGENTS / "cluster-jobs/scripts/cluster_jobs.py"), "install-hooks"] + (["--codex"] if codex else [])
        r = subprocess.run(cmd, capture_output=True, text=True, env=dict(os.environ, HOME=str(HOME)))
        out.append(f"cluster-jobs install-hooks{' --codex' if codex else ''}: "
                   + ("ok " + r.stdout.strip() if r.returncode == 0 else "FAILED " + r.stderr.strip()[-200:]))
    if "cluster-jobs" in ANTIGRAVITY_SKILLS and len(states) > 2 and states[2][0] == "missing":
        cmd = [sys.executable, str(AGENTS / "cluster-jobs/scripts/cluster_jobs.py"), "install-hooks", "--antigravity", "--python", sys.executable]
        r = subprocess.run(cmd, capture_output=True, text=True, env=dict(os.environ, HOME=str(HOME)))
        out.append("cluster-jobs install-hooks --antigravity: "
                   + ("ok " + r.stdout.strip() if r.returncode == 0 else "FAILED " + (r.stderr or r.stdout).strip()[-200:]))
    return out


# Wiring a retired skill leaves behind. Removed BEFORE its folder: a hook whose script is gone exits 2,
# and Claude Code then blocks every Bash call.
RETIRED_HOOKS = {}


def strip_hooks(p: Path, needle: str, apply: bool):
    """Drop hook entries whose command contains needle from a Claude/Codex hooks file.

    Other hooks, including ones in the same matcher group, are kept. A group or event left empty only
    because of this removal is dropped. Returns (state, detail): state is "absent", "found" (dry run),
    "removed", or "manual" (unreadable JSON: left alone)."""
    try:
        cfg = read_json(p)
    except (ValueError, OSError) as error:
        return "manual", f"{p}: not readable JSON ({error}); remove its {needle} hook by hand"
    hooks = cfg.get("hooks") if isinstance(cfg, dict) else None
    if not isinstance(hooks, dict):
        return "absent", f"{p}: no {needle} hook"
    found = 0
    new_hooks = {}
    for event, groups in hooks.items():
        if not isinstance(groups, list):
            new_hooks[event] = groups
            continue
        kept_groups = []
        for g in groups:
            inner = g.get("hooks") if isinstance(g, dict) else None
            if isinstance(inner, list):
                kept = [h for h in inner if not (isinstance(h, dict) and needle in
                                                 str(h.get("command", "")) + " " + " ".join(map(str, h.get("args", []))))]
                if len(kept) != len(inner):
                    found += len(inner) - len(kept)
                    if not kept:
                        continue
                    g = dict(g, hooks=kept)
            kept_groups.append(g)
        if groups and not kept_groups:
            continue
        new_hooks[event] = kept_groups
    if not found:
        return "absent", f"{p}: no {needle} hook"
    if not apply:
        return "found", f"{p}: {found} {needle} hook(s) to remove"
    cfg = dict(cfg, hooks=new_hooks)
    backup(p)
    # In place, like the kit's other hook edits: keeps the file's mode (often 600) and a symlinked file.
    p.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
    return "removed", f"removed {found} {needle} hook(s) from {p}"


def retire_wiring(name, apply):
    """Remove a retired skill's hooks and Antigravity plugin. Returns (todo, safe): safe is False when a
    hook could not be removed, in which case the skill folder must stay so the hook keeps working."""
    needle = RETIRED_HOOKS.get(name)
    todo, safe = [], True
    if needle:
        for p in (CLAUDE_SETTINGS, CODEX_HOOKS):
            state, detail = strip_hooks(p, needle, apply)
            if state == "absent":
                continue
            print(f"   [{name} hooks] {detail}")
            if state == "manual":
                safe = False
            else:
                todo.append(f"remove {name} hook from {p}")
    plugin = AGY_PLUGINS / name
    if plugin.exists() or plugin.is_symlink():
        todo.append(f"remove Antigravity plugin {plugin}")
        if apply:
            SKILL_BACKUPS.mkdir(parents=True, exist_ok=True)
            if plugin.is_symlink():
                plugin.unlink()
                print(f"   -> removed link {plugin}")
            else:
                dest = SKILL_BACKUPS / f"{name}.agy-plugin.bak-{TS}"
                plugin.rename(dest)
                print(f"   -> moved {plugin} to {dest}")
        else:
            print(f"   present: {plugin}")
    return todo, safe


def check_zsh():
    if ZSHRC.exists() and "eng-lanes.sh" in ZSHRC.read_text(encoding="utf-8-sig"):
        return [("ok", f"{ZSHRC} sources eng-lanes.sh")]
    return [("missing", f"{ZSHRC}: eng-lanes.sh (eng-up / eng-st helpers) not sourced")]


def apply_zsh(replace):
    if check_zsh()[0][0] == "ok":
        return []
    backup(ZSHRC)
    old = ZSHRC.read_text(encoding="utf-8-sig") if ZSHRC.exists() else ""
    ZSHRC.write_text(old + ("\n" if old and not old.endswith("\n") else "") + "\n" + (KIT / "wiring/zshrc-eng-lanes.sh").read_text(encoding="utf-8-sig"))
    return [f"appended eng-lanes.sh sourcing to {ZSHRC}"]


def check_ssh():
    have = ssh_hosts() & set(ENG_ALIASES)
    if have == set(ENG_ALIASES):
        extra = "" if (HOME / ".ssh/cm").is_dir() else " (but ~/.ssh/cm is missing: mkdir -m 700 ~/.ssh/cm)"
        return [("ok" if not extra else "manual", f"{SSH_CONFIG} has {', '.join(ENG_ALIASES)}{extra}")]
    if not have:
        return [("missing", f"{SSH_CONFIG}: no HPC cluster lanes")]
    return [("manual", f"{SSH_CONFIG} has only {sorted(have)}; merge wiring/ssh-cluster.conf by hand "
                       "(check `ssh -G <alias>` precedence; keep the existing hpc ControlPath)")]


def apply_ssh(replace):
    if check_ssh()[0][0] != "missing":
        return []
    (HOME / ".ssh/cm").mkdir(mode=0o700, parents=True, exist_ok=True)
    backup(SSH_CONFIG)
    old = SSH_CONFIG.read_text(encoding="utf-8-sig") if SSH_CONFIG.exists() else ""
    SSH_CONFIG.write_text((KIT / "wiring/ssh-cluster.conf").read_text(encoding="utf-8-sig") + "\n" + old)  # first match wins in ssh
    SSH_CONFIG.chmod(0o600)
    return [f"prepended HPC cluster lanes to {SSH_CONFIG}; authenticate with https://hpc.example.org then `eng-up`"]


LOCAL_APP_BEGIN = "<!-- local-app-troubleshoot:begin (managed by agent-skills/kit.py) -->"
LOCAL_APP_END = "<!-- local-app-troubleshoot:end -->"


def local_app_files():
    snippet = (KIT / "wiring/local-app-troubleshoot-rule.md").read_text(encoding="utf-8").strip()
    block = f"{LOCAL_APP_BEGIN}\n{snippet}\n{LOCAL_APP_END}"
    helper = str(AGENTS / "local-app-troubleshoot/scripts/local_probe.py")
    programs = list(dict.fromkeys(("python3", sys.executable)))
    commands, rules = [], []
    for action in ("discover", "probe", "listeners"):
        rules.append("prefix_rule(pattern = " + json.dumps([programs, "-I", helper, action])
                     + ', decision = "allow", justification = "User-authorized bounded diagnostics of verified local web services")')
        for program in programs:
            command = " ".join(shlex.quote(part) for part in (program, "-I", helper, action))
            commands.append(command + (" *" if action != "discover" else ""))
    return block, "\n".join(rules) + "\n", commands


def check_local_app_diagnostics():
    if os.name == "nt":
        return [("manual", "local-app diagnostic command wiring currently supports macOS/Linux; no Windows policy changed")]
    if (AGENTS / "local-app-troubleshoot").is_symlink():
        return [("manual", "privileged diagnostic helper requires a copied install; reinstall without --link --replace local-app-troubleshoot")]
    if (AGENTS / "local-app-troubleshoot").exists() and tree_diff(KIT / "skills/local-app-troubleshoot", AGENTS / "local-app-troubleshoot"):
        return [("manual", "diagnostic helper differs from reviewed kit; no new grants applied (use --replace local-app-troubleshoot)")]
    block, rules, commands = local_app_files()
    states = []
    for path in (CLAUDE_MD, CODEX_MD):
        old = path.read_text(encoding="utf-8-sig") if path.exists() else ""
        match = re.search(re.escape(LOCAL_APP_BEGIN) + r".*?" + re.escape(LOCAL_APP_END), old, re.S)
        state = ("ok" if match.group() == block else "differs") if match else ("manual" if LOCAL_APP_BEGIN in old or LOCAL_APP_END in old else "missing")
        states.append((state, str(path) + ": local diagnostic authorization block"))
    path = HOME / ".codex/rules/local-app-troubleshoot.rules"
    states.append(("ok" if path.exists() and path.read_text(encoding="utf-8") == rules else "differs" if path.exists() else "missing", str(path)))
    try:
        cfg = read_json(CLAUDE_SETTINGS)
        allow = cfg.get("permissions", {}).get("allow", [])
        excluded = cfg.get("sandbox", {}).get("excludedCommands", [])
        if not isinstance(allow, list) or not isinstance(excluded, list):
            raise ValueError("expected arrays")
        complete = all("Bash(" + c + ")" in allow and c in excluded for c in commands)
        states.append(("ok" if complete else "missing", str(CLAUDE_SETTINGS) + ": exact diagnostic commands and sandbox exclusions"))
    except (ValueError, TypeError, AttributeError):
        states.append(("manual", str(CLAUDE_SETTINGS) + ": invalid settings; left alone"))
    if "local-app-troubleshoot" in ANTIGRAVITY_SKILLS:
        snippet = (KIT / "wiring/local-app-troubleshoot-rule.md").read_text(encoding="utf-8").strip() + "\n"
        states.append(check_agy_plugin_file(
            AGY_PLUGINS / "local-app-troubleshoot/rules/AGENTS.md", snippet, "Antigravity plugin rule"))
    return states


def apply_local_app_diagnostics(replace):
    states = check_local_app_diagnostics()
    if len(states) == 1:
        return [states[0][1]]
    block, rules, commands = local_app_files()
    out = []
    for (state, _), path in zip(states[:2], (CLAUDE_MD, CODEX_MD)):
        if state not in ("missing", "differs") or state == "differs" and not replace:
            continue
        old = path.read_text(encoding="utf-8-sig") if path.exists() else ""
        if state == "differs":
            updated = re.sub(re.escape(LOCAL_APP_BEGIN) + r".*?" + re.escape(LOCAL_APP_END), lambda _: block, old, flags=re.S)
        else:
            updated = old.rstrip("\n") + ("\n\n" if old else "") + block + "\n"
        backup(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(updated, encoding="utf-8")
        out.append("wrote local diagnostic authorization into " + str(path))
    if states[2][0] == "missing" or states[2][0] == "differs" and replace:
        path = HOME / ".codex/rules/local-app-troubleshoot.rules"
        backup(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(rules, encoding="utf-8")
        out.append("wrote exact helper command rules into " + str(path))
    if states[3][0] == "missing":
        cfg = read_json(CLAUDE_SETTINGS)
        allow = cfg.setdefault("permissions", {}).setdefault("allow", [])
        excluded = cfg.setdefault("sandbox", {}).setdefault("excludedCommands", [])
        for command in commands:
            if "Bash(" + command + ")" not in allow:
                allow.append("Bash(" + command + ")")
            if command not in excluded:
                excluded.append(command)
        backup(CLAUDE_SETTINGS)
        CLAUDE_SETTINGS.parent.mkdir(parents=True, exist_ok=True)
        CLAUDE_SETTINGS.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
        out.append("added exact diagnostic commands to Claude allow/excludedCommands (no mode or domain changes)")
    if "local-app-troubleshoot" in ANTIGRAVITY_SKILLS and len(states) > 4:
        state = states[4][0]
        if state == "missing" or (state == "differs" and replace):
            # Rule-only Antigravity plugin: NO hooks and NO ~/.gemini/config/config.json edits.
            pdir = AGY_PLUGINS / "local-app-troubleshoot"
            manifest = agy_plugin_manifest("local-app-troubleshoot", "Standing read-only local web app diagnostic authorization")
            if not (pdir / "plugin.json").exists():
                atomic_write_text(pdir / "plugin.json", manifest)
            snippet = (KIT / "wiring/local-app-troubleshoot-rule.md").read_text(encoding="utf-8").strip() + "\n"
            atomic_write_text(pdir / "rules/AGENTS.md", snippet)
            out.append(f"wrote Antigravity rule-only plugin into {pdir / 'rules/AGENTS.md'} (no hooks; configure Command Allowlist in Settings UI)")
    return out


WIRING = {
    "thread-rule": (check_thread_rule, apply_thread_rule),
    "thread-hooks": (check_thread_hooks, apply_thread_hooks),
    "gitignore-threads": (check_gitignore, apply_gitignore),
    "daily-log-config": (check_daily_log, apply_daily_log),
    "cluster-hooks": (check_cluster_hooks, apply_cluster_hooks),
    "zsh-eng-lanes": (check_zsh, apply_zsh),
    "ssh-cluster": (check_ssh, apply_ssh),
    "local-app-diagnostics": (check_local_app_diagnostics, apply_local_app_diagnostics),
}


# ---------------------------------------------------------------- skills
def installed_copy(name):
    """Canonical installed copy: strictly ~/.agents/skills/<name> (never a loose agent-dir copy)."""
    if (AGENTS / name).is_dir():
        return AGENTS / name
    return None


def skill_state(name):
    src = KIT / "skills" / name
    dst = installed_copy(name)
    if dst is None:
        return "missing", "not installed", []
    d = tree_diff(src, dst)
    if not d:
        return "ok", f"{dst}" + (" (linked to kit)" if is_linked(name) else ""), []
    kv, iv = version(src), version(dst)
    ver = f"; version kit {kv} / here {iv}" if (kv or iv) and kv != iv else ""
    return "differs", (f"{dst}: {len(d)} file(s) differ; newest file kit {newest(src)} / here {newest(dst)}{ver}"), d


def link_states(name):
    out = []
    allowed = agents_for(name)
    for agent, d in LINK_DIRS.items():
        if agent not in allowed:
            continue
        p = d / name
        want = installed_copy(name) or AGENTS / name
        if p.is_symlink():
            tgt = Path(os.readlink(p))
            out.append((agent, "ok" if tgt == want else "differs", f"-> {tgt}"))
        elif p.is_dir():
            linked = p.resolve() == want.resolve()
            out.append((agent, "ok" if linked else "manual",
                        "junction" if linked else "real directory (not a link)"))
        else:
            out.append((agent, "missing", "no link"))
    return out


# ---------------------------------------------------------------- commands
def status_and_apply(names, apply, replace, link=False, retire=True):
    if link and "local-app-troubleshoot" in names:
        raise SystemExit("local-app-troubleshoot requires a copied install because its helper has saved command permissions; omit --link")
    todo = []
    for name in names:
        state, detail, diff = skill_state(name)
        print(f"\n== {name}: {state.upper()}  {detail}")
        for f in diff[:8]:
            print(f"     differs: {f}")
        if len(diff) > 8:
            print(f"     ... {len(diff) - 8} more")
        do_replace = name in replace or "all" in replace
        if link and (state == "missing" or (state == "differs" and do_replace) or (state == "ok" and not is_linked(name))):
            todo.append(f"link skill {name} to the kit")
            if apply:
                AGENTS.mkdir(parents=True, exist_ok=True)
                had_copy = (AGENTS / name).exists() and not (AGENTS / name).is_symlink()
                link_tree(name)
                print(f"   -> linked {AGENTS / name} -> {KIT / 'skills' / name}"
                      + (f" (old copy moved to {SKILL_BACKUPS / (name + '.bak-' + TS)})" if had_copy else ""))
        elif state == "missing" or (state == "differs" and do_replace):
            todo.append(f"{'replace' if state == 'differs' else 'install'} skill {name}")
            if apply:
                AGENTS.mkdir(parents=True, exist_ok=True)
                copy_tree(KIT / "skills" / name, AGENTS / name)
                print(f"   -> {'replaced (old copy moved to ' + str(SKILL_BACKUPS / (name + '.bak-' + TS)) + ')' if state == 'differs' else 'installed'} {AGENTS / name}")
        elif state == "differs":
            print(f"   kept this Mac's copy (pass --replace {name} to take the kit's; or `stage {name}` if this copy is the good one)")
        for agent, lstate, ldetail in link_states(name):
            if lstate == "ok":
                continue
            print(f"   {agent} link: {lstate} ({ldetail})")
            if lstate == "missing" and (installed_copy(name) or apply):
                todo.append(f"link {name} for {agent}")
                if apply:
                    LINK_DIRS[agent].mkdir(parents=True, exist_ok=True)
                    directory_link(installed_copy(name) or AGENTS / name, LINK_DIRS[agent] / name)
                    print(f"   -> linked {LINK_DIRS[agent] / name}")
            elif lstate == "manual" and (installed_copy(name) or apply):
                target = installed_copy(name) or AGENTS / name
                identical = target.is_dir() and not tree_diff(target, LINK_DIRS[agent] / name)
                if identical or do_replace:
                    todo.append(f"replace {agent}'s {'identical' if identical else 'real'} copy of {name} with a link")
                    if apply:
                        SKILL_BACKUPS.mkdir(parents=True, exist_ok=True)
                        dest_bak = SKILL_BACKUPS / f"{name}.{agent}.bak-{TS}"
                        (LINK_DIRS[agent] / name).rename(dest_bak)
                        directory_link(target, LINK_DIRS[agent] / name)
                        print(f"   -> linked {LINK_DIRS[agent] / name} -> {target} (old copy moved to {dest_bak})")
                else:
                    print(f"   kept {agent}'s differing real directory (pass --replace {name} to back up and link)")
            elif lstate == "differs" and do_replace:
                target = installed_copy(name) or AGENTS / name
                todo.append(f"repoint {agent}'s link for {name} -> {target}")
                if apply:
                    (LINK_DIRS[agent] / name).unlink()
                    directory_link(target, LINK_DIRS[agent] / name)
                    print(f"   -> repointed {LINK_DIRS[agent] / name} -> {target}")
        for w in SKILLS[name]:
            check, do = WIRING[w]
            for wstate, wdetail in check():
                mark = {"ok": "ok", "missing": "MISSING", "differs": "DIFFERS", "manual": "MANUAL"}[wstate]
                print(f"   [{w}] {mark}: {wdetail}")
                if wstate == "missing" or (wstate == "differs" and do_replace):
                    todo.append(f"{w}: {wdetail}")
            if apply:
                for line in do(do_replace):
                    print(f"   -> {line}")
    for name, why in RETIRED.items():
        if not retire or (isinstance(retire, set) and name not in retire):
            continue
        found = [d / name for d in (AGENTS, *LINK_DIRS.values()) if d.joinpath(name).exists() or d.joinpath(name).is_symlink()]
        needle = RETIRED_HOOKS.get(name)
        wiring = (AGY_PLUGINS / name).exists() or (AGY_PLUGINS / name).is_symlink() or bool(needle and any(
            strip_hooks(p, needle, False)[0] != "absent" for p in (CLAUDE_SETTINGS, CODEX_HOOKS)))
        if not found and not wiring:
            continue
        print(f"\n== {name}: RETIRED ({why})")
        wtodo, safe = retire_wiring(name, apply)
        todo.extend(wtodo)
        if not safe:
            if found:
                print(f"   kept {name}'s folder and links: a hook still points at them (fix the file above, then rerun)")
            continue
        for f in found:
            todo.append(f"remove retired {f}")
            if apply:
                SKILL_BACKUPS.mkdir(parents=True, exist_ok=True)
                if f.is_symlink():
                    f.unlink()
                    print(f"   -> removed link {f}")
                else:
                    dest = SKILL_BACKUPS / f"{name}.{f.parent.parent.name.lstrip('.')}.bak-{TS}"
                    f.rename(dest)
                    print(f"   -> moved {f} to {dest}")
            else:
                print(f"   present: {f}")
    print()
    if apply:
        print("applied." if todo else "nothing to do; everything already in place.")
    elif todo:
        print("`install.sh --apply` would:")
        for t in dict.fromkeys(todo):
            print(f"  - {t}")
    else:
        print("nothing to do; everything already in place.")
    print("\nNot managed here (one Mac only, deliberate): cluster-jobs poller (`cluster_jobs.py install-agent`,"
          " needs poller_host), daily-log schedule (`daily_log.py install-schedule`).")


def stage(names):
    for name in names:
        src = installed_copy(name)
        if src is None:
            print(f"{name}: not installed on this Mac; kit copy left as is")
            continue
        dst = KIT / "skills" / name
        if dst.exists() and src.resolve() == dst.resolve():
            print(f"{name}: linked to the kit; nothing to stage")
            continue
        d = tree_diff(src, dst) if dst.exists() else ["(new in kit)"]
        if not d:
            print(f"{name}: kit already matches {src}")
            continue
        if dst.exists():
            shutil.rmtree(dst)
        shutil.copytree(src, dst, ignore=shutil.ignore_patterns(*IGNORE, "*.pyc"))
        print(f"{name}: staged from {src} ({len(d)} file(s) changed)")
    block, _ = _rule_block(CLAUDE_MD)
    rule = KIT / "wiring/thread-handoff-rule.md"
    if block and block != rule.read_text(encoding="utf-8-sig").strip("\n"):
        rule.write_text(block + "\n", encoding="utf-8")
        print(f"thread-handoff rule: staged from {CLAUDE_MD}")


def _parse_codex_mcp_sections(path: Path):
    """Minimal stdlib-only TOML reader for [mcp_servers.<name>] tables (Python 3.8+ safe)."""
    servers = {}
    if not path.is_file():
        return servers
    cur = None
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        m = re.match(r"^\[mcp_servers\.([A-Za-z0-9_.\"-]+)\]$", line)
        if m:
            name = m.group(1).strip('"')
            if "." not in name:
                cur = servers.setdefault(name, {})
            else:
                cur = None
            continue
        if line.startswith("["):
            cur = None
            continue
        if cur is not None and "=" in line:
            k, v = [p.strip() for p in line.split("=", 1)]
            if k in ("command", "enabled", "cwd", "url"):
                if v in ("true", "false"):
                    cur[k] = (v == "true")
                else:
                    cur[k] = v.strip('"').strip("'")
    return servers


def audit_mcp():
    """Read-only hygiene audit of MCP configs, Codex hook timeouts, and duplicate skill roots."""
    findings = []
    per_agent = {"claude": set(), "codex": set(), "antigravity": set()}

    # 1. Claude Code (~/.claude.json)
    claude_json = HOME / ".claude.json"
    print("\n== MCP servers: Claude Code (~/.claude.json)")
    if claude_json.is_file():
        try:
            data = json.loads(claude_json.read_text(encoding="utf-8"))
        except Exception as exc:
            print(f"   ERROR reading {claude_json}: {exc}")
            data = {}
        servers = data.get("mcpServers") or {}
        if not servers:
            print("   (none)")
        for name, cfg in sorted(servers.items()):
            per_agent["claude"].add(name)
            cmd = cfg.get("command") if isinstance(cfg, dict) else None
            url = cfg.get("url") or (cfg.get("serverUrl") if isinstance(cfg, dict) else None)
            target = cmd or url or "<unknown>"
            note = ""
            if cmd and (cmd.startswith(("/", ".")) and not Path(cmd).exists()):
                note = " [MISSING BINARY]"
                findings.append(f"claude MCP `{name}` points to missing binary: {cmd}")
            elif cmd and ("-next" in cmd or "/tmp/" in cmd):
                note = " [EXPERIMENTAL PATH]"
                findings.append(f"claude MCP `{name}` points to an experimental/temporary path: {cmd}")
            print(f"   - {name}: {target}{note}")
    else:
        print("   (file absent)")

    # 2. Codex (~/.codex/config.toml)
    codex_toml = HOME / ".codex/config.toml"
    print("\n== MCP servers: Codex (~/.codex/config.toml)")
    codex_servers = _parse_codex_mcp_sections(codex_toml)
    if not codex_servers:
        print("   (none)")
    for name, cfg in sorted(codex_servers.items()):
        enabled = cfg.get("enabled", True)
        if enabled:
            per_agent["codex"].add(name)
        cmd = cfg.get("command") or cfg.get("url") or "<unknown>"
        notes = []
        if not enabled:
            notes.append("DISABLED")
            findings.append(f"codex MCP `{name}` is disabled (enabled = false); remove dead config block")
        if cfg.get("command") and cfg["command"].startswith("./"):
            notes.append("RELATIVE PATH")
            findings.append(f"codex MCP `{name}` uses fragile relative command path: {cfg['command']}")
        elif cfg.get("command") and cfg["command"].startswith("/") and not Path(cfg["command"]).exists():
            notes.append("MISSING BINARY")
            findings.append(f"codex MCP `{name}` points to missing binary: {cfg['command']}")
        elif cfg.get("command") and ("-next" in cfg["command"] or "/tmp/" in cfg["command"]):
            notes.append("EXPERIMENTAL PATH")
            findings.append(f"codex MCP `{name}` points to an experimental/temporary path: {cfg['command']}")
        tag = f" [{', '.join(notes)}]" if notes else ""
        print(f"   - {name}: {cmd}{tag}")

    # 3. Antigravity (~/.gemini/config/mcp_config.json + plugin mcp_config.json)
    print("\n== MCP servers: Antigravity (~/.gemini/config/)")
    agy_entries = []
    root_mcp = HOME / ".gemini/config/mcp_config.json"
    if root_mcp.is_file() and root_mcp.stat().st_size > 0:
        try:
            d = json.loads(root_mcp.read_text(encoding="utf-8"))
            for name, cfg in sorted((d.get("mcpServers") or {}).items()):
                agy_entries.append(("user", name, cfg))
        except Exception as exc:
            findings.append(f"antigravity mcp_config.json is invalid JSON: {exc}")
    if AGY_PLUGINS.is_dir():
        for pdir in sorted(AGY_PLUGINS.iterdir()):
            pmcp = pdir / "mcp_config.json"
            if pmcp.is_file() and pmcp.stat().st_size > 0:
                try:
                    d = json.loads(pmcp.read_text(encoding="utf-8"))
                    for name, cfg in sorted((d.get("mcpServers") or {}).items()):
                        agy_entries.append((f"plugin:{pdir.name}", name, cfg))
                except Exception as exc:
                    findings.append(f"antigravity plugin {pdir.name}/mcp_config.json invalid: {exc}")
    if not agy_entries:
        print("   (none)")
    for src, name, cfg in agy_entries:
        per_agent["antigravity"].add(name)
        eager = [t for t, tc in ((cfg.get("tools") or {}).items() if isinstance(cfg, dict) else [])
                 if isinstance(tc, dict) and tc.get("eager")]
        target = (cfg.get("serverUrl") or cfg.get("command") or "<unknown>") if isinstance(cfg, dict) else "<unknown>"
        note = f" [EAGER TOOLS: {', '.join(eager)}]" if eager else ""
        if eager:
            findings.append(f"antigravity MCP `{name}` ({src}) marks {len(eager)} tool(s) eager; disable plugin if unused")
        print(f"   - {name} ({src}): {target}{note}")

    # 4. Cross-agent parity check for user-configured MCPs (excluding Codex bundled node_repl)
    user_mcps = (per_agent["claude"] | per_agent["codex"] | per_agent["antigravity"]) - {"node_repl", "gemini-api-docs"}
    for name in sorted(user_mcps):
        missing = [a for a in ("claude", "codex", "antigravity") if name not in per_agent[a]]
        if missing:
            findings.append(f"MCP `{name}` is not configured across all agents (missing in: {', '.join(missing)})")

    # 5. Codex hooks.json timeout check (Codex clamps SessionEnd > 3s)
    if CODEX_HOOKS.is_file():
        try:
            hd = json.loads(CODEX_HOOKS.read_text(encoding="utf-8"))
            for ev in ("SessionEnd", "Stop"):
                for grp in (hd.get("hooks") or {}).get(ev, []):
                    for hk in grp.get("hooks", []):
                        t = hk.get("timeout")
                        if isinstance(t, (int, float)) and t > 3:
                            findings.append(f"codex hooks.json `{ev}` timeout={t}s exceeds 3s clamp")
        except Exception:
            pass

    # 6. Antigravity duplicate skill roots (~/.gemini/skills vs ~/.gemini/config/skills)
    legacy_gem = HOME / ".gemini/skills"
    cfg_gem = LINK_DIRS["antigravity"]
    if legacy_gem.is_dir() and cfg_gem.is_dir():
        dups = sorted({p.name for p in legacy_gem.iterdir() if not p.name.startswith(".")}
                      & {p.name for p in cfg_gem.iterdir() if not p.name.startswith(".")})
        if dups:
            findings.append(f"duplicate Antigravity skill entries in both ~/.gemini/skills and ~/.gemini/config/skills: {', '.join(dups)}")

    print("\n== Hygiene findings")
    if findings:
        for f in findings:
            print(f"   - {f}")
    else:
        print("   none; MCP configs, hook timeouts, and skill roots look clean.")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", nargs="?", default="status", choices=["status", "stage", "audit-mcp"])
    ap.add_argument("names", nargs="*", help="skills for `stage` (default: all)")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--replace", action="append", default=[], metavar="NAME|all")
    ap.add_argument("--only", action="append", default=[], metavar="NAME")
    ap.add_argument("--link", action="store_true", help="install as symlinks to this kit instead of copies")
    ap.add_argument("--retire", action="append", default=[], metavar="NAME",
                    help="uninstall this retired skill only (hooks, plugin, folder, links); installs nothing else")
    a = ap.parse_args()
    if a.command == "audit-mcp":
        print(f"agent-skills kit: {KIT}\nhome: {HOME}   python: {sys.executable}")
        audit_mcp()
        return
    names = a.only or a.names or ([] if a.retire else list(SKILLS))
    bad = [n for n in names + [r for r in a.replace if r != "all"] if n not in SKILLS]
    if bad:
        raise SystemExit(f"unknown skill(s): {bad}; known: {list(SKILLS)}")
    bad = [n for n in a.retire if n not in RETIRED]
    if bad:
        raise SystemExit(f"not retired: {bad}; retired: {list(RETIRED)}")
    if a.retire and a.command == "stage":
        raise SystemExit("--retire does not combine with stage")
    print(f"agent-skills kit: {KIT}\nhome: {HOME}   python: {sys.executable}")
    if a.command == "stage":
        stage(names)
    elif a.retire:
        status_and_apply(names, a.apply, set(a.replace), a.link, retire=set(a.retire))
    else:
        status_and_apply(names, a.apply, set(a.replace), a.link, retire=not bool(a.only or a.names))


if __name__ == "__main__":
    main()
