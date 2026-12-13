#!/usr/bin/env python3
"""Run this Mac's apps-dashboard CLI from wherever its checkout is, or set it up.

    python3 ~/.agents/skills/apps-dashboard/scripts/appsd.py <command> [args]   (scan, check, register, ...)
    python3 ~/.agents/skills/apps-dashboard/scripts/appsd.py install [--update] [--https-port N] [--port N]

The checkout is $APPS_DASHBOARD_REPO, else the LaunchAgent's WorkingDirectory, else
~/code/apps-dashboard.  Exit 3 = not installed on this Mac.

``install`` (only when the user asked for the dashboard on this Mac) is idempotent and stops at the
first problem: clone the repo if missing (an existing checkout is fast-forwarded only with
``--update``, through code_sync), run its tests, install the LaunchAgent, publish it with
``tailscale serve``, register it, link this skill from the kit, register the repo with code_sync,
then check and scan.  Ports: the loopback port defaults to the installed one, else the first free of
8790-8799; the tailnet https port to 443 (the bare URL) if free, else the loopback port's number.  A
port given explicitly that something else uses stops the install.
It runs from a copy too (``ssh host python3 - install < appsd.py``): it needs nothing beside it.
"""
import argparse
import json
import os
import plistlib
import shlex
import shutil
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

PLIST = Path("~/Library/LaunchAgents/com.ruidong.apps-dashboard.plist").expanduser()
DEFAULT_CHECKOUT = Path("~/code/apps-dashboard").expanduser()
REPO_SSH = "git@github.com:chenruidong/apps_dashboard_public.git"
REPO_GH = "chenruidong/apps_dashboard_public"
TAILSCALE = ("/usr/local/bin/tailscale", "/opt/homebrew/bin/tailscale",
             "/Applications/Tailscale.app/Contents/MacOS/Tailscale")
DESCRIPTION = "Every web app this Mac serves: status, links, codebase, LaunchAgent."


def checkout():
    candidates = []
    if os.environ.get("APPS_DASHBOARD_REPO"):
        candidates.append(Path(os.environ["APPS_DASHBOARD_REPO"]).expanduser())
    try:
        with PLIST.open("rb") as handle:
            workdir = plistlib.load(handle).get("WorkingDirectory")
        if workdir:
            candidates.append(Path(workdir))
    except (OSError, ValueError, plistlib.InvalidFileException):
        pass
    candidates.append(DEFAULT_CHECKOUT)
    for path in candidates:
        if (path / "apps_dashboard" / "__main__.py").is_file():
            return path
    return None


# ------------------------------------------------------------------ install

class Stop(Exception):
    pass


def step(title):
    print(f"\n== {title}", flush=True)


def sh(cmd, cwd=None, check=True, env=None):
    print("$ " + " ".join(shlex.quote(str(c)) for c in cmd), flush=True)
    done = subprocess.run([str(c) for c in cmd], cwd=str(cwd) if cwd else None, env=env,
                          stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    if done.stdout.strip():
        print(done.stdout.rstrip(), flush=True)
    if check and done.returncode != 0:
        raise Stop(f"`{cmd[0]} {cmd[1] if len(cmd) > 1 else ''}` exited {done.returncode}")
    return done


def find_kit():
    """The agent-skills kit: where ~/.agents/skills/thread-handoff links to, else a Dropbox folder."""
    link = Path("~/.agents/skills/thread-handoff").expanduser()
    if link.is_symlink():
        kit = link.resolve().parent.parent
        if (kit / "kit.py").is_file():
            return kit
    for pattern in ("*Dropbox*/*/agent-skills/kit.py", "*Dropbox*/agent-skills/kit.py",
                    "Library/CloudStorage/*/*/agent-skills/kit.py", "Library/CloudStorage/*/agent-skills/kit.py"):
        for hit in sorted(Path.home().glob(pattern)):
            return hit.parent
    return None


def serve_map(ts):
    """{https port: what https://<node>:<port>/ serves} from tailscale serve (TCP-only ports included)."""
    done = subprocess.run([ts, "serve", "status", "--json"], capture_output=True, text=True, stdin=subprocess.DEVNULL)
    try:
        data = json.loads(done.stdout or "{}")
    except ValueError:
        raise Stop(f"cannot read `tailscale serve status --json`: {done.stdout.strip()[:200] or done.stderr.strip()[:200]}")
    out = {int(p): "(tcp)" for p in (data.get("TCP") or {}) if p.isdigit()}
    for hostport, conf in (data.get("Web") or {}).items():
        port = hostport.rpartition(":")[2]
        if port.isdigit():
            handler = ((conf or {}).get("Handlers") or {}).get("/") or {}
            out[int(port)] = handler.get("Proxy") or json.dumps(handler)
    return out


def backend_ports(served):
    """Loopback ports that tailscale serve proxies to (an app expects them even when it is down)."""
    ports = set()
    for target in served.values():
        tail = target.rsplit(":", 1)[-1].split("/")[0]
        if "127.0.0.1" in target or "localhost" in target:
            if tail.isdigit():
                ports.add(int(tail))
    return ports


def installed_port():
    try:
        with PLIST.open("rb") as handle:
            args = plistlib.load(handle).get("ProgramArguments") or []
    except (OSError, ValueError, plistlib.InvalidFileException):
        return None
    if "--port" in args[:-1]:
        value = args[args.index("--port") + 1]
        return int(value) if str(value).isdigit() else None
    return 8790


def ours(pid):
    if not pid:
        return False
    command = subprocess.run(["ps", "-o", "command=", "-p", str(pid)], capture_output=True, text=True).stdout
    return "apps_dashboard" in command


def listener(port):
    done = subprocess.run(["lsof", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-Fpc"], capture_output=True, text=True,
                          stdin=subprocess.DEVNULL)
    lines = done.stdout.split()
    pid = next((int(l[1:]) for l in lines if l.startswith("p")), None)
    name = next((l[1:] for l in lines if l.startswith("c")), None)
    return pid, name


def update(repo, py):
    """Fast-forward through code_sync (refuses a dirty, ahead, diverged or owned checkout); else git pull --ff-only."""
    code_sync = Path("~/.agents/skills/thread-handoff/scripts/code_sync.py").expanduser()
    owner = f"appsd-install-{socket.gethostname().split('.')[0]}"
    if code_sync.is_file():
        done = sh([py, code_sync, "work-start", "--repo", repo, "--branch", "main", "--owner", owner,
                   "--available", "--update"], check=False)
        sh([py, code_sync, "release", "--repo", repo, "--owner", owner], check=False)
        if done.returncode != 0:
            raise Stop("code_sync refused to update the checkout (see above); resolve it or run without --update")
        return
    status = sh(["git", "-C", repo, "status", "--porcelain", "--branch"], check=False).stdout.splitlines()
    if len(status) != 1 or not status[0].startswith("## main"):
        raise Stop("checkout is not clean on main; not updating it")
    sh(["git", "-C", repo, "pull", "--ff-only"])


def wait_healthy(port, seconds=20):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=2) as resp:
                if resp.status == 200:
                    return True
        except OSError:
            pass
        time.sleep(1)
    return False


def install(argv):
    parser = argparse.ArgumentParser(prog="appsd.py install")
    parser.add_argument("--https-port", type=int, help="tailnet https port (default: 443 if free, else the loopback port)")
    parser.add_argument("--port", type=int, help="loopback port (default: the installed one, else first free of 8790-8799)")
    parser.add_argument("--update", action="store_true",
                        help="fast-forward an existing checkout (code_sync work-start --update; only if clean and idle)")
    parser.add_argument("--checkout", default=str(DEFAULT_CHECKOUT), help="where to clone if not installed")
    args = parser.parse_args(argv)
    os.environ["PATH"] = os.pathsep.join([os.environ.get("PATH", ""), "/usr/local/bin", "/opt/homebrew/bin"])
    py = sys.executable

    step(f"host {socket.gethostname()} · python {sys.version.split()[0]} ({py})")
    if sys.version_info < (3, 8):
        raise Stop("needs Python 3.8+")

    step("checkout")
    repo = checkout()
    if repo:
        print(f"using existing checkout {repo}" + ("" if args.update else " (not pulled; --update fast-forwards it)"))
        if args.update:
            update(repo, py)
        sh(["git", "-C", repo, "log", "-1", "--oneline"], check=False)
        sh(["git", "-C", repo, "status", "--short", "--branch"], check=False)
    else:
        repo = Path(args.checkout).expanduser()
        if repo.exists() and any(repo.iterdir()):
            raise Stop(f"{repo} exists and is not an apps-dashboard checkout; move it aside or pass --checkout")
        repo.parent.mkdir(parents=True, exist_ok=True)
        env = dict(os.environ, GIT_SSH_COMMAND="ssh -o BatchMode=yes", GIT_TERMINAL_PROMPT="0")
        if sh(["git", "clone", REPO_SSH, repo], check=False, env=env).returncode != 0:
            gh = shutil.which("gh")
            if not gh:
                raise Stop("git clone failed and gh is not installed; give this Mac GitHub access first")
            sh([gh, "repo", "clone", REPO_GH, repo])

    step("tests")
    sh([py, "-m", "unittest", "discover", "-s", "tests", "-t", "."], cwd=repo)

    step("ports")
    ts = next((t for t in TAILSCALE if os.access(t, os.X_OK)), None)
    if not ts:
        raise Stop("no tailscale CLI (Tailscale menu > Settings > Install CLI, or brew install tailscale)")
    served = serve_map(ts)
    expected = backend_ports(served)
    if args.port is None:
        mine = installed_port()
        candidates = ([mine] if mine else []) + list(range(8790, 8800))
        for port in candidates:
            pid, _ = listener(port)
            if ours(pid) or (not pid and (port == mine or port not in expected)):
                args.port = port
                break
        else:
            raise Stop("no free loopback port in 8790-8799; pass --port")
    pid, name = listener(args.port)
    if pid and not ours(pid):
        raise Stop(f"port {args.port} is taken by pid {pid} ({name}); pick another with --port")
    target = f"http://127.0.0.1:{args.port}"
    if args.https_port is None:
        mine = [p for p, t in served.items() if t.rstrip("/") == target]
        free = [p for p in (443, args.port, *range(8790, 8800)) if p not in served]
        if not mine and not free:
            raise Stop("no free tailnet https port; pass --https-port")
        args.https_port = mine[0] if mine else free[0]
    current = served.get(args.https_port)
    if current and current.rstrip("/") != target:
        raise Stop(f"tailnet https port {args.https_port} already serves {current}; pick another with --https-port")
    print(f"loopback {args.port}: {'apps-dashboard already' if pid else 'free'}; "
          f"tailnet :{args.https_port}: {'already ours' if current else 'free'}"
          + (f"; in use on the tailnet: {', '.join(str(p) for p in sorted(served))}" if served else ""))

    step("LaunchAgent")
    extra = [] if args.port == 8790 else ["--", "--port", str(args.port)]
    sh([py, "-m", "apps_dashboard", "launchagent", "install", *extra], cwd=repo)
    if not wait_healthy(args.port):
        log = Path("~/Library/Logs/apps-dashboard.log").expanduser()
        tail = log.read_text(errors="replace").splitlines()[-15:] if log.exists() else []
        raise Stop("the server did not answer on /healthz within 20 s; log tail:\n  " + "\n  ".join(tail))

    step("tailscale serve")
    if not current:
        sh([ts, "serve", "--bg", f"--https={args.https_port}", target])
    sh([ts, "serve", "status"], check=False)

    step("registry")
    sh([py, "-m", "apps_dashboard", "register", "apps-dashboard", "--port", str(args.port),
        "--https-port", str(args.https_port), "--name", "Apps dashboard", "--description", DESCRIPTION], cwd=repo)

    step("skill link")
    kit = find_kit()
    if kit and (kit / "skills" / "apps-dashboard" / "SKILL.md").is_file():
        sh([py, kit / "kit.py", "--apply", "--only", "apps-dashboard", "--link"], check=False)
    else:
        print(f"kit not found or not synced yet ({kit}); later: python3 <kit>/kit.py --apply --only apps-dashboard --link")

    step("code_sync")
    code_sync = Path("~/.agents/skills/thread-handoff/scripts/code_sync.py").expanduser()
    if code_sync.is_file():
        sh([py, code_sync, "register", "--repo", repo], check=False)
    else:
        print("thread-handoff's code_sync.py is not installed here; skipped")

    step("check")
    ok = sh([py, "-m", "apps_dashboard", "check", "apps-dashboard", "--wait", "20"], cwd=repo, check=False).returncode == 0
    step("scan")
    sh([py, "-m", "apps_dashboard", "scan"], cwd=repo, check=False)
    if not ok:
        raise Stop("check apps-dashboard failed (see above)")
    return 0


def main():
    if sys.argv[1:2] == ["install"]:
        try:
            return install(sys.argv[2:])
        except Stop as exc:
            print(f"\nSTOPPED: {exc}", file=sys.stderr)
            return 1
    repo = checkout()
    if repo is None:
        print("apps-dashboard is not installed on this Mac. If the user wants it here, run:\n"
              "  python3 ~/.agents/skills/apps-dashboard/scripts/appsd.py install", file=sys.stderr)
        return 3
    os.chdir(str(repo))
    os.execv(sys.executable, [sys.executable, "-m", "apps_dashboard", *sys.argv[1:]])


if __name__ == "__main__":
    sys.exit(main())
