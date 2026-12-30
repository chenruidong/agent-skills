#!/usr/bin/env python3
"""Asynchronous, version-pinned skill rollout: publish here, every Mac verifies it at night.

No SSH and no remote control. A tested skill is published as a pinned request in the shared
Dropbox kit (<kit>/rollouts/requests/). Each Mac runs `nightly` from its own LaunchAgent at 03:00:
for the latest request per skill it checks that Dropbox has delivered exactly the pinned files,
installs only that skill with kit.py, runs the reviewed recipe checks and an assessment without tools, in a sandbox (locked_agent.py), by each agent on that Mac, and writes a receipt (<kit>/rollouts/receipts/<id>/) and a
heartbeat (<kit>/rollouts/hosts/<tag>.json). Every file in the store has one writer.
A retire request instead uninstalls a skill that kit.py lists in RETIRED (`kit.py --retire SKILL
--apply`) and checks that no agent on the Mac still sees it.

  propagate.py publish SKILL --source TAG/AGENT --tested "what actually passed"
  propagate.py retire SKILL --tested "what actually passed"           uninstall it on every Mac
  propagate.py status [SKILL] [--all]
  propagate.py differences [SKILL]                                    installed skills that differ from the published ones
  propagate.py nightly [--only SKILL] [--retry-failed] [--dry-run]     (what 03:00 runs)
  propagate.py schedule install|uninstall|status [--hour 3 --minute 0] [--kit PATH] [--codex PATH] [--claude PATH] [--antigravity PATH] [--claude-token FILE]
  propagate.py last                                                    the latest nightly block of the log

Recipes are reviewed Python checks in the selected skill. Agent assessment is read-only; fixes
belong at the tested source, followed by a new publish. Python 3.8+, standard library only.
"""
import argparse
import ast
import contextlib
import datetime as dt
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import plistlib
import re
import shutil
import signal
import subprocess
import sys
import time
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parent))
import locked_agent  # noqa: E402

# Read by programs that start this one unattended: this line, exactly.
AGENTS_RUN_LOCKED = 1

VERSION = "2.4.1"
AGENTS = ("codex", "claude", "antigravity")
AGENT_BINS = {"codex": "codex", "claude": "claude", "antigravity": "agy"}
IGNORE = {"__pycache__", ".pytest_cache", ".DS_Store"}
DEFAULT_STATE = Path.home() / ".local/state/skill-propagate"
DEFAULT_LOCAL = Path.home() / ".config/skill-propagate/local.json"
NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,63}\Z")
ID = re.compile(r"[a-zA-Z0-9-]{1,100}\Z")
LABEL = "com.ruidong.skill-propagate"
STALE_HOURS = 36  # a Mac whose nightly run is older than this is reported as not running
AGENT_PLACES = ("~/.local/bin", "/opt/homebrew/bin", "/usr/local/bin",
                "/Applications/Antigravity.app/Contents/Resources/app/bin")


def require(ok, message):
    if not ok:
        raise ValueError(message)


def read(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def save(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp-" + uuid.uuid4().hex)
    tmp.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(str(tmp), str(path))


def stamp():
    return dt.datetime.now(dt.timezone.utc).isoformat()


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def tree(path):
    path = Path(path).resolve()
    require(path.is_dir() and (path / "SKILL.md").is_file(), "Skill missing or not hydrated: " + str(path))
    result = {}
    for current, dirs, files in os.walk(str(path)):
        dirs[:] = sorted(d for d in dirs if d not in IGNORE)
        for d in dirs:
            require(not Path(current, d).is_symlink(), "Nested skill symlinks are unsupported")
        for f in sorted(files):
            if f in IGNORE or f.endswith(".pyc"):
                continue
            p = Path(current, f)
            require(not p.is_symlink(), "Nested skill symlinks are unsupported")
            result[p.relative_to(path).as_posix()] = hashlib.sha256(p.read_bytes()).hexdigest()
    return result


def package(kit, skill):
    kit = Path(kit).expanduser().resolve()
    require(NAME.fullmatch(skill), "Invalid skill name")
    # Pin installer and managed wiring as well as the selected skill. Unrelated
    # skill files are excluded. A drifted installer must be reviewed/retested.
    support = [kit / "kit.py"] + sorted((kit / "wiring").rglob("*"))
    files = {"skills/" + skill + "/" + k: v for k, v in tree(kit / "skills" / skill).items()}
    for p in support:
        if p.is_file() and not any(part in IGNORE for part in p.parts):
            require(not p.is_symlink(), "Installer/wiring symlinks are unsupported")
            files[p.relative_to(kit).as_posix()] = hashlib.sha256(p.read_bytes()).hexdigest()
    require("kit.py" in files, "Missing kit.py")
    return {"files": files, "fingerprint": digest(files)}


def inside(root, value):
    require(isinstance(value, str) and value and "\\" not in value, "Use a relative POSIX recipe path")
    rel = PurePosixPath(value)
    require(not rel.is_absolute() and ".." not in rel.parts, "Recipe path escapes the selected skill")
    p = (Path(root) / value).resolve()
    require(Path(root).resolve() in p.parents and p.exists(), "Missing recipe path: " + value)
    return p


def recipe_for(kit, skill):
    root = Path(kit) / "skills" / skill
    if (root / "propagation.json").exists():
        recipe = read(root / "propagation.json")
    elif skill == "thread-handoff":
        recipe = {"checks": [{"kind": "unittest", "path": "tests", "timeout": 420},
                             {"kind": "adapter", "path": "scripts/verify_thread_handoff.py",
                              "args": ["--host", "{host}", "--agent", "{agent}",
                                       "--evidence", "{evidence}", "--executable", "{executable}"],
                              "timeout": 360}],
                  "instructions": "Require the unit tests to pass and review agent compatibility. The native workflow probe is not run at night, because it starts an agent that cannot be locked in; its missing result is expected and is no reason to block. Name it as a limitation."}
    elif (root / "tests").is_dir():
        recipe = {"checks": [{"kind": "unittest", "path": "tests", "timeout": 180}],
                  "instructions": "Review the skill instructions and host-local unit test results for this agent."}
    else:
        raise ValueError("Add a reviewed propagation.json to the skill; no checks can be inferred")
    require(set(recipe) <= {"checks", "instructions"}, "Unknown recipe fields")
    require(isinstance(recipe.get("instructions", ""), str), "Recipe instructions must be text")
    checks = recipe.get("checks")
    require(isinstance(checks, list) and 0 < len(checks) <= 20, "Recipe needs 1-20 checks")
    for c in checks:
        require(set(c) <= {"kind", "path", "args", "timeout"}, "Unknown check fields")
        check_root = root
        if c.get("kind") == "adapter":
            require(skill == "thread-handoff" and c.get("path") == "scripts/verify_thread_handoff.py",
                    "Unknown built-in adapter")
            check_root = Path(__file__).resolve().parents[1]
        p = inside(check_root, c.get("path"))
        require(c.get("kind") in ("unittest", "script", "adapter"), "Unknown check kind")
        require((c["kind"] == "unittest" and p.is_dir()) or
                (c["kind"] in ("script", "adapter") and p.is_file() and p.suffix == ".py"), "Wrong check path type")
        require(isinstance(c.get("timeout", 180), int) and 1 <= c.get("timeout", 180) <= 900,
                "Check timeout must be 1-900 seconds")
        require(isinstance(c.get("args", []), list) and
                all(isinstance(a, str) for a in c.get("args", [])), "Check args must be a string list")
        require(c["kind"] != "unittest" or not c.get("args"), "unittest has no additional args")
    return recipe


@contextlib.contextmanager
def lock(path, owner):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        path.mkdir()
    except FileExistsError:
        raise ValueError("Busy or interrupted job; inspect retained lock before recovery: " + str(path))
    save(path / "owner.json", dict(owner, pid=os.getpid(), at=stamp()))
    try:
        yield
    finally:
        (path / "owner.json").unlink()
        path.rmdir()


def bounded(argv, cwd, timeout, stdin=None, env=None):
    argv = [str(a) for a in argv]
    if os.name == "nt" and argv[0].lower().endswith((".cmd", ".bat")):
        raise ValueError("Use a native .exe agent executable, not a .cmd/.bat launcher")
    options = {"start_new_session": True} if os.name != "nt" else \
        {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
    p = subprocess.Popen(argv, cwd=str(cwd), env=env, stdin=subprocess.PIPE,
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                         text=True, encoding="utf-8", **options)
    try:
        out, err = p.communicate(stdin, timeout=timeout)
        return {"argv": argv, "exit": p.returncode, "stdout": out, "stderr": err, "timeout": False}
    except BaseException as error:
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(p.pid)], capture_output=True)
        else:
            os.killpg(p.pid, signal.SIGKILL)
        out, err = p.communicate()
        if not isinstance(error, subprocess.TimeoutExpired):
            raise
        return {"argv": argv, "exit": None, "stdout": out, "stderr": err, "timeout": True}


def response_schema():
    fields = {k: {"type": "string"} for k in ("host", "agent", "skill", "fingerprint", "summary")}
    fields.update(verdict={"type": "string", "enum": ["passed", "blocked"]},
                  evidence={"type": "array", "items": {"type": "string"}},
                  limitations={"type": "array", "items": {"type": "string"}})
    return {"type": "object", "properties": fields, "required": list(fields), "additionalProperties": False}


def skill_eligible(kit, skill, agent):
    """Honor kit.py's per-agent eligibility (AGENTS_FOR + opt-in ANTIGRAVITY_SKILLS) without executing kit.py."""
    require(agent in AGENTS, "Unknown agent: " + str(agent))
    kit_py = Path(kit) / "kit.py"
    if not kit_py.is_file():
        return True
    try:
        mod = ast.parse(kit_py.read_text(encoding="utf-8-sig"))
    except (OSError, SyntaxError):
        return True
    agents_for = None
    antigravity_skills = None
    for node in mod.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            name = node.targets[0].id
            if name in ("AGENTS_FOR", "ANTIGRAVITY_SKILLS"):
                try:
                    val = ast.literal_eval(node.value)
                except (ValueError, SyntaxError):
                    continue
                if name == "AGENTS_FOR" and isinstance(val, dict):
                    agents_for = val
                elif name == "ANTIGRAVITY_SKILLS" and isinstance(val, (set, list, tuple)):
                    antigravity_skills = set(val)
    if agent == "antigravity":
        return True if antigravity_skills is None else (skill in antigravity_skills)
    if agents_for is not None and skill in agents_for:
        return agent in tuple(agents_for[skill])
    return True


def discovery_path(agent, skill):
    if agent == "codex":
        return Path.home() / ".codex/skills" / skill
    if agent == "claude":
        return Path.home() / ".claude/skills" / skill
    if agent == "antigravity":
        return Path.home() / ".gemini/config/skills" / skill
    raise ValueError("Unknown agent: " + str(agent))


def assessment(agent, execution):
    require(agent in AGENTS, "Unknown agent: " + str(agent))
    require(not execution.get("signed_out"), "Claude's sign-in was refused or has expired")
    require(execution["exit"] == 0 and not execution["timeout"], "Native agent failed or timed out")
    require(not execution["tools"], "Unexpected tool use during packet assessment")
    text = execution["answer"]
    try:
        result = json.loads(text[text.index("{"):text.rindex("}") + 1])
    except ValueError:
        raise ValueError("Missing or invalid structured assessment")
    schema = response_schema()["properties"]
    require(isinstance(result, dict) and set(result) == set(schema), "Missing or invalid structured assessment")
    require(all(isinstance(result[k], str) for k in
                ("host", "agent", "skill", "fingerprint", "summary", "verdict")), "Assessment string fields invalid")
    require(all(isinstance(result[k], list) and all(isinstance(x, str) for x in result[k])
                for k in ("evidence", "limitations")), "Assessment lists invalid")
    require(result["verdict"] == "passed" and result["evidence"] and result["summary"], "Agent did not verify compatibility")
    return result


def own_version():
    return digest(tree(Path(__file__).resolve().parents[1]))


# ------------------------------------------------------------------ retiring a skill everywhere
def retired_in_kit(kit, skill):
    """True when kit.py lists skill in RETIRED and has --retire (parsed, never executed)."""
    try:
        text = (Path(kit) / "kit.py").read_text(encoding="utf-8-sig")
        mod = ast.parse(text)
    except (OSError, SyntaxError):
        return False
    for node in mod.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name) \
                and node.targets[0].id == "RETIRED":
            try:
                value = ast.literal_eval(node.value)
            except ValueError:
                return False
            return isinstance(value, dict) and skill in value and '"--retire"' in text
    return False


def retire_package(kit):
    """A retirement runs only kit.py, so only kit.py is pinned."""
    path = Path(kit).expanduser().resolve() / "kit.py"
    require(path.is_file() and not path.is_symlink(), "Missing kit.py")
    files = {"kit.py": hashlib.sha256(path.read_bytes()).hexdigest()}
    return {"files": files, "fingerprint": digest(files)}


def leftovers(skill, agent):
    """What of a retired skill one agent on this Mac can still see or run; empty when it is gone."""
    home = Path.home()
    places = [home / ".agents/skills" / skill] + {
        "codex": [home / ".codex/skills" / skill],
        "claude": [home / ".claude/skills" / skill],
        "antigravity": [home / ".gemini/config/skills" / skill, home / ".gemini/config/plugins" / skill]}[agent]
    left = [str(x) for x in places if x.exists() or x.is_symlink()]
    hooks = {"codex": home / ".codex/hooks.json", "claude": home / ".claude/settings.json"}.get(agent)
    if hooks and hooks.is_file():
        try:
            cfg = json.loads(hooks.read_text(encoding="utf-8-sig") or "{}")
        except (OSError, ValueError):
            return left + ["unreadable %s" % hooks]
        groups = [g for v in ((cfg.get("hooks") if isinstance(cfg, dict) else None) or {}).values()
                  if isinstance(v, list) for g in v if isinstance(g, dict)]
        commands = [str(h.get("command", "")) + " " + " ".join(map(str, h.get("args", [])))
                    for g in groups for h in (g.get("hooks") if isinstance(g.get("hooks"), list) else [])
                    if isinstance(h, dict)]
        if any("skills/%s/" % skill in c for c in commands):
            left.append("%s hook in %s" % (skill, hooks))
    return left


def retire_worker(request, state=None):
    """Uninstall one retired skill on this Mac (kit.py --retire) and check one agent no longer sees it."""
    require(set(request) == {"job", "attempt", "machine", "agent", "skill", "package", "kind"} and
            request["kind"] == "retire", "Unknown retire job fields")
    require(ID.fullmatch(request["job"]) and ID.fullmatch(request["attempt"]), "Invalid job identity")
    require(request["agent"] in AGENTS and NAME.fullmatch(request["skill"]), "Invalid skill/agent")
    machine = request["machine"]
    root = Path(state or DEFAULT_STATE)
    directory = root / "jobs" / request["job"] / request["attempt"]
    directory.mkdir(parents=True, exist_ok=True)
    receipt = directory / "receipt.json"
    if receipt.exists():
        cached = read(receipt)
        require(cached["request_sha256"] == digest(request), "Attempt reused with different inputs")
        return cached
    require(not (directory / "started.json").exists(),
            "Attempt interrupted; inspect this host's job before explicit retry: " + str(directory))
    result = {"job": request["job"], "attempt": request["attempt"], "host": machine["id"],
              "agent": request["agent"], "skill": request["skill"], "fingerprint": request["package"]["fingerprint"],
              "request_sha256": digest(request), "verifier": VERSION, "verifier_sha256": own_version(),
              "at": stamp(), "state": "failed", "evidence": str(directory)}
    with lock(root / "worker.lock", {"job": request["job"], "attempt": request["attempt"]}):
        save(directory / "started.json", {"request_sha256": digest(request), "at": stamp()})
        try:
            kit = Path(machine["kit"]).expanduser().resolve()
            tag = Path.home() / ".config/thread-handoff/host"
            require(tag.is_file() and tag.read_text().strip() == machine["tag"],
                    "Wrong host or missing thread-handoff host tag")
            require(retire_package(kit) == request["package"], "kit.py drift or Dropbox not ready; retirement refused")
            require(retired_in_kit(kit, request["skill"]), "kit.py does not retire %s; retirement refused" % request["skill"])
            before = leftovers(request["skill"], request["agent"])
            env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1", PYTHONUTF8="1")
            run = bounded([sys.executable, kit / "kit.py", "--retire", request["skill"], "--apply"], kit, 120, env=env)
            save(directory / "retire.json", run)
            require(run["exit"] == 0 and not run["timeout"], "kit.py --retire failed")
            left = leftovers(request["skill"], request["agent"])
            require(not left, "Still present after kit.py --retire: " + "; ".join(left))
            result.update(state="retired", removed=before, verification="kit-retire-and-absence-check")
        except Exception as error:
            result["error"] = str(error)
        save(receipt, result)
    return result


def run_job(job, state=None):
    return retire_worker(job, state) if job.get("kind") == "retire" else worker(job, state)


def worker(request, state=None):
    """Install and verify one pinned skill for one agent on this Mac; returns the receipt."""
    require(set(request) == {"job", "attempt", "machine", "agent", "skill", "package", "recipe", "tested"},
            "Unknown job fields")
    require(ID.fullmatch(request["job"]) and ID.fullmatch(request["attempt"]), "Invalid job identity")
    require(request["agent"] in AGENTS and NAME.fullmatch(request["skill"]), "Invalid skill/agent")
    machine = request["machine"]
    root = Path(state or DEFAULT_STATE)
    root.mkdir(parents=True, exist_ok=True)
    directory = root / "jobs" / request["job"] / request["attempt"]
    directory.mkdir(parents=True, exist_ok=True)
    receipt = directory / "receipt.json"
    if receipt.exists():
        cached = read(receipt)
        require(cached["request_sha256"] == digest(request), "Attempt reused with different inputs")
        return cached
    require(not (directory / "started.json").exists(),
            "Attempt interrupted; inspect this host's job before explicit retry: " + str(directory))
    result = {"job": request["job"], "attempt": request["attempt"], "host": machine["id"],
              "agent": request["agent"], "skill": request["skill"], "fingerprint": request["package"]["fingerprint"],
              "request_sha256": digest(request), "verifier": VERSION, "verifier_sha256": own_version(),
              "at": stamp(), "state": "failed", "evidence": str(directory)}
    with lock(root / "worker.lock", {"job": request["job"], "attempt": request["attempt"]}):
        save(directory / "started.json", {"request_sha256": digest(request), "at": stamp()})
        try:
            kit = Path(machine["kit"]).expanduser().resolve()
            tag = Path.home() / ".config/thread-handoff/host"
            require(tag.is_file() and tag.read_text().strip() == machine["tag"],
                    "Wrong host or missing thread-handoff host tag")
            require(package(kit, request["skill"]) == request["package"],
                    "Source version drift or Dropbox not ready; installation refused")
            require(recipe_for(kit, request["skill"]) == request["recipe"], "Verification recipe drift")
            require("retire=not bool(a.only or a.names)" in (kit / "kit.py").read_text(),
                    "Kit lacks scoped retirement fix; installation refused")
            require(skill_eligible(kit, request["skill"], request["agent"]),
                    "Skill %s is not enabled for %s" % (request["skill"], request["agent"]))
            env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1", PYTHONUTF8="1")
            install = bounded([sys.executable, kit / "kit.py", "--apply", "--only",
                               request["skill"], "--replace", request["skill"]], kit, 120, env=env)
            save(directory / "install.json", install)
            require(install["exit"] == 0 and not install["timeout"], "Scoped skill installation failed")
            installed = Path.home() / ".agents/skills" / request["skill"]
            require(tree(installed) == tree(kit / "skills" / request["skill"]),
                    "Installed skill differs from tested source")
            discovery = discovery_path(request["agent"], request["skill"])
            require(discovery.exists() and discovery.resolve() == installed.resolve(),
                    "Selected agent's discovery link is missing or manual")
            executable = (machine.get("agents") or {}).get(request["agent"]) or ""
            install_only = (request["agent"] == "antigravity" and not executable)
            checks = []
            for index, check in enumerate(request["recipe"]["checks"]):
                if check["kind"] == "adapter":  # it starts an agent with the person's own hooks and with commands: that cannot be locked, so never unattended
                    result["not_run"] = "the native workflow probe; it only runs when a person starts it: verify_thread_handoff.py --attended"
                    continue
                p = inside(installed, check["path"])
                if check["kind"] == "unittest":
                    argv = [sys.executable, "-m", "unittest", "discover", "-s", str(p), "-p", "test_*.py", "-v"]
                else:
                    replacements = {"{agent}": request["agent"], "{host}": machine["tag"], "{evidence}": str(directory)}
                    require(not {"{executable}", "--attended"} & set(check.get("args", [])), "A check may not start an agent itself")
                    argv = [sys.executable, str(p)] + [replacements.get(a, a) for a in check.get("args", [])]
                outcome = bounded(argv, installed, check.get("timeout", 180), env=env)
                save(directory / ("check-%02d.json" % index), outcome)
                require(outcome["exit"] == 0 and not outcome["timeout"],
                        "Verification check %d failed; source repair required" % index)
                if check["kind"] == "unittest":
                    require(re.search(r"Ran [1-9][0-9]* tests?", outcome["stderr"] + outcome["stdout"]), "No unit tests ran")
                checks.append({"check": check, "exit": outcome["exit"],
                               "output": (outcome["stdout"] + outcome["stderr"])[-12000:]})
            if install_only:
                require(package(kit, request["skill"]) == request["package"] and
                        tree(installed) == tree(kit / "skills" / request["skill"]), "Version changed during verification")
                result.update(state="installed-unassessed", checks=len(checks),
                              verification="installed-and-recipe-checked-no-agy-cli",
                              note="Antigravity CLI (agy) is not installed on this Mac; installed and checked, native assessment skipped.")
            else:
                schema = json.dumps(response_schema())
                prompt = ("You are performing one authorized narrow compatibility verification, not a coding task. "
                          "The parent command owns installation, tests and handoff records. This scratch packet has no repository/thread store. "
                          "Assess only this selected installed skill for this host and agent. Do not repair files, run commands, "
                          "use MCP, delegate, start services, change auth, or propagate further. Tests below were run by the host worker. "
                          "The host worker already verified that discovery_link resolves to installed and matches the pinned kit tree; "
                          "the supplied SKILL.md and check output are self-contained, and you have no tools. "
                          "Read the supplied instructions and evidence, identifying real incompatibilities. Return passed only if "
                          "the requested checks and instructions support compatibility; return blocked if evidence is insufficient. "
                          "Describe limits: this assessment does not prove untested skill behavior, hooks or jobs. "
                          "Do not require other hosts to have verified this rollout already. "
                          "Answer with one JSON object and nothing else, by this schema: " + schema + "\n" +
                          json.dumps({"host": machine["id"], "agent": request["agent"], "skill": request["skill"],
                                      "fingerprint": request["package"]["fingerprint"],
                                      "installed": str(installed),
                                      "discovery_link": str(discovery),
                                      "source_tested": request["tested"], "recipe": request["recipe"], "checks": checks}, indent=2) +
                          "\nInstalled SKILL.md:\n" + (installed / "SKILL.md").read_text(encoding="utf-8"))
                (directory / "prompt.txt").write_text(prompt, encoding="utf-8")
                execution = locked_agent.ask(request["agent"], executable, prompt, 240)  # no tools, no settings of the person's, all of it in a sandbox
                save(directory / "native.json", execution)
                review = assessment(request["agent"], execution)
                for key in ("host", "agent", "skill", "fingerprint"):
                    require(review[key] == result[key], "Assessment identity mismatch: " + key)
                require(package(kit, request["skill"]) == request["package"] and
                        tree(installed) == tree(kit / "skills" / request["skill"]), "Version changed during verification")
                result.update(state="passed", assessment=review, checks=len(checks),
                              verification="recipe-checks-and-agent-assessment" + ("-native-workflow-not-tried" if "not_run" in result else ""))
        except Exception as error:
            result["error"] = str(error)
        save(receipt, result)
    return result


# ------------------------------------------------------------------ the shared rollout store
def host_tag():
    p = Path.home() / ".config/thread-handoff/host"
    require(p.is_file() and p.read_text().strip(), "This Mac has no thread-handoff host tag (" + str(p) + ")")
    return p.read_text().strip()


def store(kit):
    return Path(kit) / "rollouts"


def find_kit(given=None, local=None):
    for candidate in (given, (local or {}).get("kit"), str(Path(__file__).resolve().parents[3])):
        if candidate:
            path = Path(candidate).expanduser()
            if (path / "kit.py").is_file() and (path / "skills").is_dir():
                return path.resolve()
    raise ValueError("Cannot find the shared agent-skills kit; pass --kit <path>")


def local_config(path=None):
    path = Path(path or DEFAULT_LOCAL)
    return read(path) if path.exists() else {}


def requests(kit):
    """Published requests, ignoring partial and Dropbox conflicted copies (file name must equal its id)."""
    folder = store(kit) / "requests"
    found = []
    for p in sorted(folder.glob("*.json")) if folder.is_dir() else []:
        try:
            r = read(p)
        except (OSError, ValueError):
            continue
        if isinstance(r, dict) and r.get("schema") == 2 and r.get("id") == p.stem and ID.fullmatch(p.stem) \
                and NAME.fullmatch(r.get("skill", "")):
            found.append(r)
    return sorted(found, key=lambda r: (r["created"], r["id"]))


def latest(found):
    newest = {}
    for r in found:
        newest[r["skill"]] = r
    return newest


def receipts(kit, rid):
    """The newest receipt per host/agent for one request."""
    folder = store(kit) / "receipts" / rid
    best = {}
    for p in sorted(folder.glob("*.json")) if folder.is_dir() else []:
        try:
            r = read(p)
        except (OSError, ValueError):
            continue
        if not isinstance(r, dict) or r.get("job") != rid or r.get("agent") not in AGENTS:
            continue
        key = "%s/%s" % (r.get("host"), r["agent"])
        if key not in best or r.get("at", "") > best[key].get("at", ""):
            best[key] = r
    return best


def heartbeats(kit):
    folder = store(kit) / "hosts"
    beats = {}
    for p in sorted(folder.glob("*.json")) if folder.is_dir() else []:
        try:
            b = read(p)
        except (OSError, ValueError):
            continue
        if isinstance(b, dict) and b.get("tag") == p.stem:
            beats[p.stem] = b
    return beats


def publish(kit, skill, source, tested):
    tag = host_tag()
    machine, _, agent = source.partition("/")
    require(agent in AGENTS, "Source is <host tag>/codex, <host tag>/claude, or <host tag>/antigravity")
    require(machine == tag, "Publish on the Mac where the source pair was tested (this Mac is " + tag + ")")
    require(skill_eligible(kit, skill, agent), "Skill %s is not enabled for %s" % (skill, agent))
    require(tested.strip(), "Describe actual source testing; an untested source cannot propagate")
    rid = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ-") + skill + "-" + uuid.uuid4().hex[:8]
    request = {"schema": 2, "id": rid, "created": stamp(), "skill": skill, "source": source, "tested": tested,
               "package": package(kit, skill), "recipe": recipe_for(kit, skill), "publisher": VERSION}
    path = store(kit) / "requests" / (rid + ".json")
    require(not path.exists(), "Request id collision; publish again")
    save(path, request)
    return request


def publish_retire(kit, skill, tested):
    tag = host_tag()
    require(NAME.fullmatch(skill), "Invalid skill name")
    require(retired_in_kit(kit, skill),
            "kit.py must list %s in RETIRED and support --retire before it is retired everywhere" % skill)
    require(tested.strip(), "Describe actual testing of the retirement; an untested removal cannot propagate")
    rid = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ-") + skill + "-retire-" + uuid.uuid4().hex[:8]
    request = {"schema": 2, "kind": "retire", "id": rid, "created": stamp(), "skill": skill, "source": tag,
               "tested": tested, "package": retire_package(kit), "publisher": VERSION}
    path = store(kit) / "requests" / (rid + ".json")
    require(not path.exists(), "Request id collision; publish again")
    save(path, request)
    return request


def retire_waiting_reason(kit, request):
    try:
        if retire_package(kit) != request["package"]:
            return ("kit.py differs from the published version: Dropbox has not delivered it yet, or it was edited "
                    "after publishing (test and publish the retirement again)")
        if not retired_in_kit(kit, request["skill"]):
            return "kit.py no longer retires this skill"
    except ValueError as error:
        return str(error)
    return None


def waiting_reason(kit, request):
    """Why this Mac cannot verify the request yet (None when it can). These retry every night."""
    try:
        if package(kit, request["skill"]) != request["package"]:
            return ("kit files differ from the published version: Dropbox has not delivered them yet, or the skill "
                    "was edited after publishing (test and publish again)")
        if recipe_for(kit, request["skill"]) != request["recipe"]:
            return "the verification recipe differs from the published one (publish again)"
    except ValueError as error:
        return str(error)
    return None


def interrupted(state, rid, agent):
    """Local attempts for this request and agent that started but never wrote a receipt."""
    found = []
    for d in sorted((Path(state) / "jobs" / rid).glob("*")):
        try:
            started = (d / "started.json").exists() and not (d / "receipt.json").exists()
            ours = started and read(d / "agent.json").get("agent") == agent
        except (OSError, ValueError):
            ours = False
        if ours:
            found.append(d)
    return found


def changed(a, b):
    """The files in which two versions of a skill differ, as short text."""
    names = sorted(k for k in set(a) | set(b) if a.get(k) != b.get(k))
    return ", ".join(names[:4]) + (" and %d more" % (len(names) - 4) if len(names) > 4 else "")


def differences(kit, only=None):
    """[(skill, what is not as published on this Mac)]. Reads and reports only.

    An installed copy is compared with the published version, or with the kit's source if the skill was never published.
    A skill that is linked to the kit has no copy of its own: an unpublished edit of the source is live there at once."""
    folder, newest, out = Path(kit) / "skills", latest(requests(kit)), []
    for name in sorted({x.parent.name for x in folder.glob("*/SKILL.md")} | set(newest)):
        request = newest.get(name)
        if (only and name not in only) or not NAME.fullmatch(name):
            continue
        if request and request.get("kind") == "retire":
            left = []
            for agent in AGENTS:
                try:
                    if [x for x in leftovers(name, agent) if not x.startswith("unreadable ")]:
                        left.append(agent)
                except (OSError, ValueError, TypeError, AttributeError):
                    pass                                # settings that cannot be read do not show that it is still here
            if left:
                out.append((name, "for " + "/".join(left) + ", it was retired but is still installed here"))
            continue
        try:
            prefix = "skills/" + name + "/"
            published = {k[len(prefix):]: v for k, v in request["package"]["files"].items() if k.startswith(prefix)} if request else None
            source = tree(folder / name)
            edited = published is not None and source != published
            if edited:
                out.append((name, "the kit's source is not the published version (edited since, or still syncing): " + changed(source, published)))
            places = {}
            for agent in AGENTS:
                path = discovery_path(agent, name)
                if path.exists():                       # also for an agent that the kit no longer enables
                    places.setdefault(path.resolve(), []).append(agent)
                elif path.is_symlink():
                    out.append((name, "for %s, the link to it leads nowhere" % agent))
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
            out.append((name, "could not be compared: " + str(error)[:200]))
            continue
        for place, agents in places.items():
            who = "for " + "/".join(agents) + ", "
            try:
                if place == (folder / name).resolve():
                    if edited:
                        out.append((name, who + "it is linked to the kit, so the unpublished source is in use here"))
                    continue
                here = tree(place)
                if published is None and here != source:
                    out.append((name, who + "the installed copy differs from the kit's source, which was never published: " + changed(here, source)))
                elif published is not None and here != published:
                    out.append((name, who + "the installed copy is not the published version%s: %s" % (
                        ", but the same as the kit's source" if here == source else "", changed(here, published))))
            except (OSError, ValueError) as error:
                out.append((name, who + "could not be compared: " + str(error)[:200]))
    return out


def nightly(kit, local, state=DEFAULT_STATE, only=None, retry_failed=False, dry_run=False, run=None, say=print,
            auto_discover=False, local_path=None):
    """Verify every pending rollout for each agent on this Mac. Returns False if anything failed."""
    run = run or run_job
    tag = host_tag()
    configured = dict(local.get("agents") or {})
    agents = {}
    discovered_new = False
    for a in AGENTS:
        exe = configured.get(a)
        if not exe and auto_discover:
            exe = find_agent(a)
            if exe:
                configured[a] = exe
                discovered_new = True
        agents[a] = exe
    if discovered_new and not dry_run and local_path and Path(local_path).is_file():
        updated_local = dict(local, agents=configured)
        save(local_path, updated_local)
    machine = {"id": tag, "tag": tag, "kit": str(kit), "agents": {a: agents[a] or "" for a in AGENTS}}
    beat = {"tag": tag, "started": stamp(), "kit": str(kit), "python": sys.executable, "verifier": VERSION,
            "agents": {a: agents[a] for a in AGENTS}, "schedule": local.get("schedule"), "results": []}
    ok = True
    with lock(Path(state) / "nightly.lock", {"nightly": tag}):
        for skill, request in sorted(latest(requests(kit)).items()):
            if only and skill not in only:
                continue
            have = receipts(kit, request["id"])
            retiring = request.get("kind") == "retire"
            reason = retire_waiting_reason(kit, request) if retiring else waiting_reason(kit, request)
            for agent in AGENTS:
                pair = tag + "/" + agent
                prev = have.get(pair)
                has_agy_app = (agent == "antigravity" and (Path.home() / ".gemini/config").is_dir())
                outcome = None
                if retiring:
                    # Every pair, the publishing Mac included: removal is host-wide and checked per agent.
                    if prev and prev.get("state") == "retired":
                        outcome = "retired"
                    elif prev and not retry_failed:
                        outcome = "failed earlier (%s); run `nightly --retry-failed` after checking" % prev.get("error", "?")[:160]
                    elif interrupted(state, request["id"], agent) and not retry_failed:
                        outcome = "an earlier attempt was interrupted; inspect it, then `nightly --retry-failed`"
                    elif reason:
                        outcome = "waiting: " + reason
                    elif dry_run:
                        outcome = "would retire"
                elif pair == request["source"]:
                    outcome = "source"
                elif not skill_eligible(kit, skill, agent):
                    outcome = "skipped: %s is not enabled for %s" % (skill, agent)
                elif not agents[agent] and not has_agy_app:
                    outcome = "skipped: %s is not installed on this Mac" % agent
                elif prev and prev.get("state") == "passed":
                    outcome = "passed"
                elif prev and prev.get("state") == "installed-unassessed" and not agents[agent]:
                    outcome = "installed-unassessed"
                elif prev and prev.get("state") not in ("passed", "installed-unassessed") and not retry_failed:
                    outcome = "failed earlier (%s); run `nightly --retry-failed` after checking" % prev.get("error", "?")[:160]
                elif interrupted(state, request["id"], agent) and not retry_failed:
                    outcome = "an earlier attempt was interrupted; inspect it, then `nightly --retry-failed`"
                elif reason:
                    outcome = "waiting: " + reason
                elif dry_run:
                    outcome = "would install (no agy CLI)" if (agent == "antigravity" and not agents[agent]) else "would verify"
                if outcome is None:
                    attempt = uuid.uuid4().hex
                    save(Path(state) / "jobs" / request["id"] / attempt / "agent.json", {"agent": agent})
                    if retiring:
                        job = {"job": request["id"], "attempt": attempt, "machine": machine, "agent": agent,
                               "skill": skill, "package": request["package"], "kind": "retire"}
                    else:
                        job = {"job": request["id"], "attempt": attempt, "machine": machine, "agent": agent,
                               "skill": skill, "package": request["package"], "recipe": request["recipe"],
                               "tested": request["tested"]}
                    say("%s %s: %s %s" % (skill, pair, "retiring" if retiring else "verifying", request["id"]))
                    try:
                        receipt = run(job, state)
                    except Exception as error:
                        receipt = {"job": request["id"], "attempt": attempt, "host": tag, "agent": agent, "skill": skill,
                                   "fingerprint": request["package"]["fingerprint"], "at": stamp(), "state": "failed",
                                   "error": str(error)}
                    save(store(kit) / "receipts" / request["id"] / ("%s-%s-%s.json" % (tag, agent, attempt)), receipt)
                    if receipt["state"] in ("passed", "retired"):
                        outcome = receipt["state"]
                    elif receipt["state"] == "installed-unassessed":
                        outcome = "installed-unassessed: " + receipt.get("note", "no agy CLI")[:200]
                    else:
                        outcome = receipt["state"] + ": " + receipt.get("error", "?")[:300]
                    ok = ok and receipt["state"] in ("passed", "installed-unassessed", "retired")
                say("%s %s: %s" % (skill, pair, outcome))
                beat["results"].append({"id": request["id"], "skill": skill, "agent": agent, "outcome": outcome})
        try:
            found = differences(kit)                # all skills, after the installs, so what they fixed is not named
        except Exception as error:                  # a report must never fail the rollout
            found = [("all", "could not be compared: " + str(error)[:200])]
        beat["differences"] = [{"skill": name, "what": what} for name, what in found]
        for name, what in found:
            say("differs: %s: %s" % (name, what))
        beat["finished"] = stamp()
        if not dry_run:
            save(store(kit) / "hosts" / (tag + ".json"), beat)
    return ok


def age_hours(when):
    try:
        then = dt.datetime.fromisoformat(when)
    except (TypeError, ValueError):
        return None
    return (dt.datetime.now(dt.timezone.utc) - then).total_seconds() / 3600


def status(kit, skill=None, show_all=False, say=print):
    found = requests(kit)
    chosen = found if show_all else list(latest(found).values())
    chosen = [r for r in chosen if not skill or r["skill"] == skill]
    beats = heartbeats(kit)
    if not chosen:
        say("No published rollouts%s in %s" % (" for " + skill if skill else "", store(kit)))
    for request in sorted(chosen, key=lambda r: (r["skill"], r["created"])):
        retiring = request.get("kind") == "retire"
        say("%s  %s%s\n  published %s from %s; fingerprint %s" % (
            request["skill"], request["id"], "  (RETIRE: uninstall everywhere)" if retiring else "", request["created"],
            request["source"], request["package"]["fingerprint"][:12]))
        have = receipts(kit, request["id"])
        tags = sorted(set(beats) | {k.split("/")[0] for k in have} | {request["source"].split("/")[0]})
        for tag in tags:
            notes = {r["agent"]: r["outcome"] for r in (beats.get(tag) or {}).get("results", []) if r.get("id") == request["id"]}
            for agent in AGENTS:
                pair = tag + "/" + agent
                if pair == request["source"] and not retiring:
                    state = "source (tested before publishing)"
                elif pair in have:
                    r = have[pair]
                    if r.get("state") == "passed":
                        state = "PASSED at %s" % r.get("at", "?")[:16]
                    elif r.get("state") == "retired":
                        state = "RETIRED at %s" % r.get("at", "?")[:16]
                    elif r.get("state") == "installed-unassessed":
                        state = "INSTALLED-UNASSESSED at %s (%s)" % (r.get("at", "?")[:16], r.get("note", "no agy CLI")[:160])
                    else:
                        state = "%s at %s: %s" % (r.get("state", "?").upper(), r.get("at", "?")[:16], r.get("error", "?")[:200])
                else:
                    state = notes.get(agent) or "not yet run (next nightly run)"
                say("  %-18s %s" % (pair, state))
    if beats:
        say("Macs:")
    for tag, beat in sorted(beats.items()):
        last = beat.get("finished") or beat.get("started")
        hours = age_hours(last) if beat.get("started") else None
        if beat.get("schedule") is None:
            note = "no nightly schedule installed"
        elif hours is None:
            note = "registered %s, no nightly run yet" % (beat.get("registered") or "?")[:16]
        elif hours > STALE_HOURS:
            note = "LAST NIGHTLY RUN %s (%.0f h ago): asleep, off, or the job is failing" % (last[:16], hours)
        else:
            note = "last nightly run %s" % last[:16]
        say("  %-10s %s; schedule %s" % (tag, note, beat.get("schedule") or "none"))
        for d in beat.get("differences") or []:
            if not skill or d["skill"] in (skill, "all"):
                say("             differs: %s: %s" % (d["skill"], d["what"]))


# ------------------------------------------------------------------ the nightly LaunchAgent
def schedule_paths():
    return (Path("~/Library/LaunchAgents/%s.plist" % LABEL).expanduser(),
            Path("~/Library/Logs/skill-propagate.log").expanduser())


def launch_path():
    return ":".join([str(Path(p).expanduser()) for p in AGENT_PLACES] + ["/usr/bin", "/bin", "/usr/sbin", "/sbin"])


def build_plist(python, script, hour, minute, log):
    return {"Label": LABEL,
            "ProgramArguments": [str(python), str(script), "nightly"],
            "StartCalendarInterval": {"Hour": hour, "Minute": minute},
            "RunAtLoad": False,
            "ProcessType": "Background",
            "EnvironmentVariables": {"PATH": launch_path(), "PYTHONUNBUFFERED": "1", "SKILL_PROPAGATE_SCHEDULED": "1"},
            "StandardOutPath": str(log),
            "StandardErrorPath": str(log)}


def find_agent(agent, given=None):
    if given:
        path = Path(given).expanduser()
        require(path.is_file() and os.access(str(path), os.X_OK), "Not an executable: " + str(path))
        return str(path)
    binary = AGENT_BINS.get(agent, agent)
    found = shutil.which(binary, path=os.environ.get("PATH", "") + os.pathsep + launch_path())
    # Keep the launcher path (often a symlink into a versioned folder that self-updates replace).
    return os.path.abspath(found) if found else None


def launchctl(*args):
    p = subprocess.run(["launchctl"] + list(args), capture_output=True, text=True, timeout=30)
    return p.returncode, p.stdout, p.stderr


def next_run(hour, minute, now=None):
    now = now or dt.datetime.now()
    following = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    return following if following > now else following + dt.timedelta(days=1)


def schedule(args, say=print):
    require(sys.platform == "darwin", "The nightly schedule is a macOS LaunchAgent; this is not a Mac")
    plist_path, log = schedule_paths()
    domain = "gui/%d" % os.getuid()
    service = "%s/%s" % (domain, LABEL)
    loaded = lambda: launchctl("print", service)[0] == 0  # noqa: E731
    local = local_config(args.local)
    if args.action == "uninstall":
        launchctl("bootout", service)
        if plist_path.exists():
            plist_path.unlink()
            say("removed %s (the log %s stays)" % (plist_path, log))
        local["schedule"] = None
        save(Path(args.local or DEFAULT_LOCAL), local)
        kit = find_kit(args.kit, local)
        beat = heartbeats(kit).get(host_tag()) or {"tag": host_tag()}
        beat["schedule"] = None
        save(store(kit) / "hosts" / (beat["tag"] + ".json"), beat)
        return 0
    if args.action == "install":
        require(0 <= args.hour <= 23 and 0 <= args.minute <= 59, "--hour is 0-23 and --minute 0-59")
        kit = find_kit(args.kit, local)
        tag = host_tag()
        script = kit / "skills/propagate/scripts/propagate.py"
        require(script.is_file(), "No propagate.py in the kit: " + str(script))
        agents = {a: find_agent(a, getattr(args, a)) for a in AGENTS}
        python = args.python or sys.executable
        if getattr(args, "claude_token", None):  # only its place is kept
            place = os.path.abspath(os.path.expanduser(args.claude_token))
            locked_agent.token_in(place)
            local["claude_token_file"] = place
        local.update(schema=1, kit=str(kit), python=python, agents=agents,
                     schedule="%02d:%02d" % (args.hour, args.minute))
        save(Path(args.local or DEFAULT_LOCAL), local)
        want = plistlib.dumps(build_plist(python, script, args.hour, args.minute, log))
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
            for _ in range(4):
                code, out, err = launchctl("bootstrap", domain, str(plist_path))
                if code == 0:
                    break
                time.sleep(2)
            else:
                raise ValueError("launchctl bootstrap failed (%s); run `launchctl bootstrap %s %s` yourself"
                                 % ((err or out).strip()[-150:], domain, plist_path))
            say("installed %s" % plist_path)
        else:
            say("already installed, unchanged")
        beat = heartbeats(kit).get(tag) or {"tag": tag}
        beat.update(tag=tag, registered=beat.get("registered") or stamp(), kit=str(kit), python=python,
                    agents=agents, schedule=local["schedule"], verifier=VERSION)
        save(store(kit) / "hosts" / (tag + ".json"), beat)
        for agent in AGENTS:
            say("  %-11s %s" % (agent, agents[agent] or "not found: that agent's pairs are skipped here (--%s PATH)" % agent))
        if agents["claude"] and not local.get("claude_token_file"):
            say("  Claude has no sign-in for nightly checks on this Mac (--claude-token FILE)")
    if not plist_path.exists():
        say("%s is not installed (`schedule install`)" % LABEL)
        return 1
    plan = plistlib.loads(plist_path.read_bytes())
    when = plan.get("StartCalendarInterval") or {}
    hour, minute = when.get("Hour", 0), when.get("Minute", 0)
    say("%s: %s, daily at %02d:%02d (next %s)" % (LABEL, "loaded" if loaded() else "NOT loaded", hour, minute,
                                                   next_run(hour, minute).strftime("%Y-%m-%d %H:%M")))
    say("  runs:  %s" % " ".join(plan["ProgramArguments"]))
    say("  log:   %s   (`last` shows the latest run)" % log)
    for line in launchctl("print", service)[1].splitlines():
        if line.strip().startswith(("state =", "runs =", "last exit code =")):
            say("  " + line.strip())
    return 0 if loaded() else 1


def last(say=print):
    log = schedule_paths()[1]
    if not log.exists():
        say("no log yet: %s" % log)
        return 1
    lines = log.read_text(errors="replace").splitlines()
    starts = [i for i, line in enumerate(lines) if line.startswith("== skill-propagate nightly ")]
    if not starts:
        say("no nightly run recorded in %s" % log)
        return 1
    block = lines[starts[-1]:]
    for line in block[:200]:
        say(line)
    if not any(line.startswith("== finished") for line in block):
        say("(no 'finished' line: that run did not complete, or is still going)")
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="command", required=True)
    s = sub.add_parser("publish", help="Pin the tested skill as a rollout every Mac verifies at its next nightly run")
    s.add_argument("skill")
    s.add_argument("--source", required=True, help="<this Mac's host tag>/codex, /claude, or /antigravity: the pair that tested it")
    s.add_argument("--tested", required=True, help="Actual testing/evidence completed on the source pair")
    s = sub.add_parser("retire", help="Uninstall a skill kit.py lists in RETIRED on every Mac at its next nightly run")
    s.add_argument("skill")
    s.add_argument("--tested", required=True, help="Actual testing of the retirement (for example kit.py --retire in a scratch HOME)")
    s = sub.add_parser("status", help="Every Mac's result for the latest rollout of each skill")
    s.add_argument("skill", nargs="?")
    s.add_argument("--all", action="store_true", help="include superseded rollouts")
    s = sub.add_parser("differences", help="Skills on this Mac that differ from the published version (reads only)")
    s.add_argument("skill", nargs="?")
    s = sub.add_parser("nightly", help="Verify pending rollouts for each agent on this Mac (the 03:00 job)")
    s.add_argument("--only", action="append")
    s.add_argument("--retry-failed", action="store_true")
    s.add_argument("--dry-run", action="store_true")
    s.add_argument("--state", type=Path, default=DEFAULT_STATE)
    s = sub.add_parser("schedule", help="This Mac's nightly LaunchAgent")
    s.add_argument("action", choices=("install", "uninstall", "status"))
    s.add_argument("--hour", type=int, default=3)
    s.add_argument("--minute", type=int, default=0)
    s.add_argument("--codex")
    s.add_argument("--claude")
    s.add_argument("--antigravity")
    s.add_argument("--claude-token", help="a file that only you can read, with a token from `claude setup-token`; only its place is kept")
    s.add_argument("--python")
    sub.add_parser("last", help="The latest nightly run in the log")
    for s in sub.choices.values():
        s.add_argument("--kit", help="the shared agent-skills kit (default: this Mac's configured kit)")
        s.add_argument("--local", help=argparse.SUPPRESS)
    args = ap.parse_args(argv)
    try:
        local = local_config(args.local)
        if args.command == "publish":
            kit = find_kit(args.kit, local)
            request = publish(kit, args.skill, args.source, args.tested)
            print("Published %s (%s @ %s)\n  %s\nEach Mac with the nightly schedule installs and verifies it at its next "
                  "run; `propagate.py status %s` shows where it stands." % (
                      request["id"], request["skill"], request["package"]["fingerprint"][:12],
                      store(kit) / "requests" / (request["id"] + ".json"), request["skill"]))
        elif args.command == "retire":
            kit = find_kit(args.kit, local)
            request = publish_retire(kit, args.skill, args.tested)
            print("Published %s (retire %s, kit.py @ %s)\n  %s\nEach Mac with the nightly schedule uninstalls it at its "
                  "next run and checks every agent; `propagate.py status %s` shows where it stands." % (
                      request["id"], request["skill"], request["package"]["fingerprint"][:12],
                      store(kit) / "requests" / (request["id"] + ".json"), request["skill"]))
        elif args.command == "status":
            status(find_kit(args.kit, local), args.skill, args.all)
        elif args.command == "differences":
            found = differences(find_kit(args.kit, local), [args.skill] if args.skill else None)
            print("\n".join("%s: %s" % d for d in found) or "No differences.")
        elif args.command == "nightly":
            kit = find_kit(args.kit, local)
            print("== skill-propagate nightly %s on %s%s" % (dt.datetime.now().strftime("%Y-%m-%d %H:%M"), host_tag(),
                                                            " (dry run)" if args.dry_run else ""), flush=True)
            ok = nightly(kit, local, args.state, args.only, args.retry_failed, args.dry_run,
                         say=lambda m: print(m, flush=True), auto_discover=True,
                         local_path=Path(args.local or DEFAULT_LOCAL))
            print("== finished %s, exit %d" % (dt.datetime.now().strftime("%Y-%m-%d %H:%M"), 0 if ok else 1), flush=True)
            return 0 if ok else 1
        elif args.command == "schedule":
            return schedule(args)
        else:
            return last()
    except Exception as error:
        print("Refused: " + str(error), file=sys.stderr)
        if args.command == "nightly":
            print("== finished %s, exit 2" % dt.datetime.now().strftime("%Y-%m-%d %H:%M"), flush=True)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
