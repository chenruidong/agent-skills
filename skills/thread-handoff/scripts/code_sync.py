#!/usr/bin/env python3
"""Checked local Git synchronization. Python 3.8+, stdlib; never updates HPC cluster.

Fetch is automatic; work-start and checkpoint require an intended branch and owner.
Ownership is cooperative, persistent, per checkout, and never expires automatically.
"""
from __future__ import annotations
import argparse
import datetime as dt
import hashlib
import json
import os
import platform
import shlex
import shutil
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
import threadstore as ts

VERSION = '2.3.0'
CONFIG = Path(os.environ.get('CODE_SYNC_CONFIG', str(Path.home() / '.config/code-sync/repos.json')))
ENV = dict(os.environ, GIT_OPTIONAL_LOCKS='0', GIT_TERMINAL_PROMPT='0', GCM_INTERACTIVE='Never')
ENV.setdefault('GIT_SSH_COMMAND', 'ssh -o BatchMode=yes -o ConnectTimeout=10')

class Refused(RuntimeError):
    pass

def run(argv, cwd=None, timeout=45):
    try:
        p = subprocess.run([str(x) for x in argv], cwd=cwd, env=ENV, text=True,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise Refused(str(exc))
    if p.returncode:
        raise Refused((p.stderr or p.stdout).strip()[-1500:] or 'command failed: ' + str(argv))
    return p.stdout.strip()

def git(root, *args):
    return run(['git', '-C', root, *args])

def optional(root, *args):
    try:
        return git(root, *args)
    except Refused:
        return ''

def repository(path):
    path = Path(path).expanduser().resolve()
    root = Path(git(path, 'rev-parse', '--show-toplevel')).resolve()
    common = Path(git(root, 'rev-parse', '--git-common-dir'))
    if not common.is_absolute():
        common = root / common
    return root, common.resolve()

def guarded_host(root):
    tag = Path.home() / '.config/thread-handoff/host'
    host = os.environ.get('HOST_TAG') or (tag.read_text().strip() if tag.exists() else '')
    return host == 'hpc' or str(root).startswith('/hpc/') or platform.system() not in ('Darwin', 'Windows') and ('hpc' in platform.node().lower() or 'cluster' in platform.node().lower())

def require_local(root):
    if guarded_host(root):
        raise Refused('HPC cluster checkout: use cluster-jobs live guard and its existing update workflow; this helper will not fetch, update, commit or push here.')

def personal_repo(root):
    return ts.icloud_scope(ts.main_worktree_root(root) or root) is not None

def utc():
    return dt.datetime.now(dt.timezone.utc).isoformat()

def atomic_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + '.tmp-' + str(os.getpid()))
    tmp.write_text(json.dumps(data, indent=2) + '\n', encoding='utf-8')
    os.replace(str(tmp), str(path))

def lease_path(root, common):
    key = hashlib.sha256(os.path.normcase(str(root)).encode()).hexdigest()[:24]
    return common / 'code-sync' / (key + '.json')

def read_lease(root, common):
    path = lease_path(root, common)
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except (ValueError, OSError) as exc:
        raise Refused('Unreadable ownership record; resolve manually: ' + str(path) + ': ' + str(exc))

@contextmanager
def transaction(common):
    """Serialize helper operations across all worktrees, including background fetch."""
    folder = common / 'code-sync'
    folder.mkdir(exist_ok=True)
    lock = folder / 'operation.lock'
    try:
        fd = os.open(str(lock), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        raise Refused('Another sync operation is running (or interrupted); inspect before removing ' + str(lock))
    try:
        with os.fdopen(fd, 'w') as f:
            f.write(json.dumps({'pid': os.getpid(), 'at': utc()}))
        yield
    finally:
        lock.unlink()

def snapshot(root, common):
    branch = optional(root, 'symbolic-ref', '--quiet', '--short', 'HEAD')
    head = git(root, 'rev-parse', 'HEAD')
    upstream = optional(root, 'rev-parse', '--abbrev-ref', '--symbolic-full-name', '@{upstream}')
    ahead = behind = None
    if upstream:
        counts = git(root, 'rev-list', '--left-right', '--count', 'HEAD...@{upstream}').split()
        ahead, behind = map(int, counts)
    return {'repo': str(root), 'branch': branch or '(detached)', 'head': head, 'upstream': upstream or None,
            'ahead': ahead, 'behind': behind, 'changes': git(root, 'status', '--porcelain=v1', '--untracked-files=normal').splitlines(),
            'owner': read_lease(root, common)}

def branch_check(root, branch):
    run(['git', 'check-ref-format', '--branch', branch])
    actual = optional(root, 'symbolic-ref', '--quiet', '--short', 'HEAD')
    if actual != branch:
        raise Refused('Intended branch ' + branch + '; checkout is ' + (actual or 'detached') + '. Locate/create an isolated worktree; do not switch a busy checkout.')
    for wt in git(root, 'worktree', 'list', '--porcelain').split('\n\n'):
        lines = wt.splitlines()
        if 'branch refs/heads/' + branch in lines and lines and Path(lines[0][9:]).resolve() != root:
            raise Refused('Intended branch also checked out elsewhere: ' + lines[0])
    gd = Path(git(root, 'rev-parse', '--absolute-git-dir'))
    for name in ('index.lock', 'MERGE_HEAD', 'CHERRY_PICK_HEAD', 'REVERT_HEAD', 'rebase-merge', 'rebase-apply', 'BISECT_LOG'):
        if (gd / name).exists():
            raise Refused('Git operation in progress: ' + str(gd / name))

def owner_check(root, common, owner, required=False):
    lease = read_lease(root, common)
    if lease and lease.get('owner') != owner:
        raise Refused('Checkout busy: owned by ' + str(lease.get('owner')) + '; use another task branch/worktree. Ownership never expires automatically.')
    if required and not lease:
        raise Refused('Run work-start and claim this checkout before checkpoint/release.')
    return lease

def remote_check(root, remote):
    if remote not in git(root, 'remote').splitlines():
        raise Refused('No configured remote named ' + remote)

def fetch(root, remote):
    remote_check(root, remote)
    # No prune, no checked-out branch refspec, no interactive credentials.
    git(root, '-c', 'fetch.prune=false', 'fetch', '--no-tags', remote,
        '+refs/heads/*:refs/remotes/' + remote + '/*')

def process_hints(root):
    """Read-only cwd hints on macOS. Explicit availability assessment is still required on every OS."""
    if platform.system() != 'Darwin' or not shutil.which('lsof'):
        return {'probe': 'unavailable', 'note': 'Assess running agents/services/jobs manually; --available is your declaration.'}
    try:
        p = subprocess.run(['lsof', '-n', '-P', '-a', '-d', 'cwd', '-Fpcn'], capture_output=True, text=True, timeout=5)
        rows, row = [], {}
        for line in p.stdout.splitlines():
            if line.startswith('p'):
                row = {'pid': line[1:]}
            elif line.startswith('c'):
                row['command'] = line[1:]
            elif line.startswith('n'):
                value = line[1:]
                if value == str(root) or value.startswith(str(root) + os.sep):
                    rows.append(dict(row, cwd=value))
        return {'probe': 'cwd hints only; does not prove idle', 'processes': rows}
    except (OSError, subprocess.TimeoutExpired):
        return {'probe': 'unavailable'}

def register(root, remote):
    if personal_repo(root):
        raise Refused('Personal iCloud repository: local Git only; do not register it for work remote fetching.')
    CONFIG.parent.mkdir(parents=True, exist_ok=True)
    # Separate config lock so concurrent starts in different repositories cannot lose registrations.
    lock = CONFIG.with_suffix('.lock')
    try:
        fd = os.open(str(lock), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        raise Refused('Registry busy: ' + str(lock))
    try:
        os.close(fd)
        cfg = json.loads(CONFIG.read_text()) if CONFIG.exists() else {'repos': []}
        rows = [x for x in cfg['repos'] if x['path'] != str(root)]
        rows.append({'path': str(root), 'remote': remote})
        atomic_json(CONFIG, {'repos': sorted(rows, key=lambda x: x['path'])})
    finally:
        lock.unlink()

def work_start(root, common, args):
    require_local(root)
    branch_check(root, args.branch)
    if not args.available:
        raise Refused('Availability not established. Inspect ownership, running agents, services and jobs; use --available only once safe. A clean tree alone is insufficient.')
    with transaction(common):
        existing = owner_check(root, common, args.owner)
        if existing:
            if existing.get('branch') != args.branch:
                raise Refused('Owner branch changed; inspect and release explicitly.')
            return dict(snapshot(root, common), state='already-owned', note='No update during ongoing work. Release at handoff, then start again at the next work boundary.')
        before = snapshot(root, common)
        if personal_repo(root):
            state = 'local-dirty-preserved' if before['changes'] else 'local-current'
            lease = {'owner': args.owner, 'branch': args.branch, 'repo': str(root), 'started': utc(),
                     'head_at_start': before['head'], 'availability': 'declared by caller', 'state': state}
            atomic_json(lease_path(root, common), lease)
            return dict(snapshot(root, common), state=state, local_only=True)
        remote_check(root, args.remote)
        fetch(root, args.remote)                 # failure refuses start; do not mistake stale refs for current
        branch_check(root, args.branch)
        current = snapshot(root, common)
        upstream_remote = optional(root, 'config', '--get', 'branch.' + args.branch + '.remote')
        upstream_merge = optional(root, 'config', '--get', 'branch.' + args.branch + '.merge')
        if current['upstream'] and (upstream_remote != args.remote or upstream_merge != 'refs/heads/' + args.branch):
            raise Refused('Upstream does not match intended remote/branch; inspect branch tracking before updating: ' + str(current['upstream']))
        if current['ahead'] and current['behind']:
            raise Refused('Diverged: preserved local commits and files; resolve separately.')
        state = 'current'
        if current['changes']:
            state = 'dirty-preserved'          # claim for continuing own local work; never stash/reset
        elif current['behind']:
            if not args.update:
                raise Refused('Behind; pass --update at this checked work boundary for fast-forward only.')
            # Pin the inspected SHA; concurrent fetch cannot change our target, and Git rechecks files.
            target = git(root, 'rev-parse', '@{upstream}')
            branch_check(root, args.branch)
            if git(root, 'rev-parse', 'HEAD') != before['head'] or git(root, 'status', '--porcelain'):
                raise Refused('Checkout changed during preflight; retry after availability assessment.')
            git(root, '-c', 'merge.autoStash=false', 'merge', '--ff-only', '--no-overwrite-ignore', target)
            state = 'updated'
        elif current['upstream'] is None:
            state = 'no-upstream'              # new task branch; first checkpoint can establish it
        elif current['ahead']:
            state = 'ahead-preserved'
        lease = {'owner': args.owner, 'branch': args.branch, 'repo': str(root), 'started': utc(),
                 'head_at_start': git(root, 'rev-parse', 'HEAD'), 'availability': 'declared by caller', 'state': state}
        atomic_json(lease_path(root, common), lease)
        register(root, args.remote)
        return dict(snapshot(root, common), state=state)

def checkpoint(root, common, args):
    require_local(root)
    with transaction(common):
        branch_check(root, args.branch)
        owner_check(root, common, args.owner, required=True)
        personal = personal_repo(root)
        if not personal and not args.branch.startswith('task/'):
            raise Refused('Checkpoint requires an isolated task/<name> branch; do not publish unfinished work to a shared branch.')
        if not personal:
            remote_check(root, args.remote)
        paths = args.paths or []
        if paths:
            if not args.message:
                raise Refused('--message required for named-file checkpoint.')
            for value in paths:
                rel = Path(value)
                if rel.is_absolute() or '..' in rel.parts or value == '.' or value.startswith(':'):
                    raise Refused('Use exact relative task-owned files, no pathspec magic: ' + value)
                target = root / rel
                if target.is_dir():
                    raise Refused('Name files individually, not a directory: ' + value)
            staged = git(root, 'diff', '--cached', '--name-only', '-z').split('\0')
            foreign = set(filter(None, staged)) - set(paths)
            if foreign:
                raise Refused('Unrelated staged files preserved; reconcile first: ' + ', '.join(sorted(foreign)))
            git(root, '--literal-pathspecs', 'add', '--', *paths)
            staged = list(filter(None, git(root, 'diff', '--cached', '--name-only', '-z').split('\0')))
            if set(staged) - set(paths):
                raise Refused('Index changed concurrently; preserve and inspect.')
            if staged:
                git(root, 'commit', '-m', args.message)
        head = git(root, 'rev-parse', 'HEAD')
        if personal:
            result = dict(snapshot(root, common), state='committed-local', local_only=True,
                          verified_local_head=head)
        else:
            # Explicit source/destination; no force, no --all, no push.default dependence.
            git(root, 'push', '--set-upstream', args.remote, 'HEAD:refs/heads/' + args.branch)
            remote_sha = git(root, 'ls-remote', '--heads', args.remote, 'refs/heads/' + args.branch).split()
            if not remote_sha or remote_sha[0] != head:
                raise Refused('Push returned but exact remote HEAD could not be verified; keep ownership and inspect.')
            result = dict(snapshot(root, common), state='pushed', verified_remote_head=head)
        if args.release:
            if result['changes']:
                raise Refused('Checkpoint saved, but local work remains. Ownership retained; log exact remaining files and release explicitly only when idle.')
            lease_path(root, common).unlink()
            result['released'] = True
        return result

def release(root, common, args):
    require_local(root)
    with transaction(common):
        lease = owner_check(root, common, args.owner, required=True)
        result = snapshot(root, common)
        lease_path(root, common).unlink()
        return dict(result, state='released', previous_owner=lease, note='Local changes/commits listed here remain host-local unless pushed; record them in the handoff.')

def fetch_all():
    cfg = json.loads(CONFIG.read_text()) if CONFIG.exists() else {'repos': []}
    rows = []
    seen = set()
    for item in cfg['repos']:
        try:
            root, common = repository(item['path'])
            require_local(root)
            if personal_repo(root):
                rows.append({'repo': str(root), 'state': 'skipped-local-only'})
                continue
            key = (str(common), item['remote'])
            if key in seen:
                continue
            seen.add(key)
            with transaction(common):
                before = git(root, 'rev-parse', 'HEAD')
                fetch(root, item['remote'])
                rows.append({'repo': str(root), 'state': 'fetched', 'head_unchanged': before == git(root, 'rev-parse', 'HEAD')})
        except (Refused, OSError, ValueError) as exc:
            rows.append({'repo': item['path'], 'state': 'refused', 'error': str(exc)})
    result = {'at': utc(), 'repos': rows}
    atomic_json(CONFIG.with_name('last-fetch.json'), result)
    return result

def hook_context(cwd, owner):
    try:
        root, common = repository(cwd)
        lease = read_lease(root, common)
        branch = optional(root, 'symbolic-ref', '--quiet', '--short', 'HEAD') or '(detached)'
        if guarded_host(root):
            return '[code-sync] HPC cluster: preserve cluster-jobs guards; no automatic checkout updates.'
        if personal_repo(root):
            if lease:
                return ('[code-sync] Personal iCloud checkout ' + str(root) + ' on ' + branch + ' owned by ' +
                        str(lease.get('owner')) + '. ' +
                        ('Continue own local work; checkpoint exact task-owned files locally, then release when idle.'
                         if lease.get('owner') == owner else
                         'Use a separate branch/worktree for concurrent work; preserve this checkout.'))
            return ('[code-sync] Personal iCloud repo: local Git checkpoints and repo-local threads. Infer the intended '
                    'branch, inspect availability, then run code_sync.py work-start --repo ' + shlex.quote(str(root)) +
                    ' --branch <intended-branch> --owner ' + shlex.quote(owner) + ' --available. '
                    'No fetch, pull, push or work fetch registration. Use checkpoint with exact task-owned files; '
                    'record the local SHA. Concurrent tasks still require separate checkouts.')
        if lease:
            return '[code-sync] Checkout ' + str(root) + ' on ' + branch + ' owned by ' + str(lease.get('owner')) + '. ' + ('Continue own work; do not pull mid-task. Checkpoint task-owned files and push before handoff, then release.' if lease.get('owner') == owner else 'Use a separate task branch/worktree for concurrent work; do not update this checkout.')
        return ('[code-sync] Before coding: infer intended branch from thread/user, inspect availability (other agents/services/jobs), then run code_sync.py work-start --repo ' + shlex.quote(str(root)) + ' --branch <intended-branch> --owner ' + shlex.quote(owner) + ' --available --update. This fetches and fast-forwards only a matching idle clean checkout. Dirty/ahead work is preserved; mismatch/divergence/busy refuses. Concurrent tasks need separate worktrees. Hooks never pull/push. At handoff use checkpoint on task/<name> with exact files; verify remote SHA and record it.')
    except Refused:
        return ''

def install_schedule():
    script = str(Path(__file__).resolve())
    if platform.system() == 'Darwin':
        import plistlib
        label = 'com.agent-skills.code-fetch'
        path = Path.home() / 'Library/LaunchAgents' / (label + '.plist')
        logs = Path.home() / 'Library/Logs/code-sync'
        logs.mkdir(parents=True, exist_ok=True)
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists():
            shutil.copy2(path, path.with_suffix('.plist.bak-' + dt.datetime.now().strftime('%Y%m%dT%H%M%S')))
        cfg = {'Label': label, 'ProgramArguments': [sys.executable, script, 'fetch-all'],
               'StartInterval': 600, 'RunAtLoad': True, 'ProcessType': 'Background',
               'EnvironmentVariables': {'PATH': os.environ.get('PATH', '/usr/bin:/bin')},
               'StandardOutPath': str(logs / 'fetch.log'), 'StandardErrorPath': str(logs / 'fetch.err')}
        path.write_bytes(plistlib.dumps(cfg))
        service = 'gui/' + str(os.getuid()) + '/' + label
        # Only this helper's own service, never other jobs/masters.
        subprocess.run(['launchctl', 'bootout', service], capture_output=True)
        run(['launchctl', 'bootstrap', 'gui/' + str(os.getuid()), str(path)])
        return {'state': 'installed', 'schedule': str(path), 'interval_seconds': 600}
    if platform.system() == 'Windows':
        # Use an explicit Python executable and argument path; no Git Bash, symlink, or admin needed.
        quote = lambda s: "'" + s.replace("'", "''") + "'"
        task = 'AgentSkills-CodeFetch'
        cmd = "$a=New-ScheduledTaskAction -Execute " + quote(sys.executable) + ' -Argument ' + quote('"' + script + '" fetch-all') + "; $t=New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 10); Register-ScheduledTask -TaskName " + quote(task) + ' -Action $a -Trigger $t -Force | Out-Null'
        # Preserve an existing task definition before replacing only our named service.
        old = subprocess.run(['schtasks.exe', '/Query', '/TN', task, '/XML'], capture_output=True, text=True)
        if old.returncode == 0:
            dest = CONFIG.parent / ('fetch-task-before-' + dt.datetime.now().strftime('%Y%m%dT%H%M%S') + '.xml')
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(old.stdout, encoding='utf-8')
        run(['powershell.exe', '-NoProfile', '-Command', cmd])
        return {'state': 'installed', 'task': task, 'interval_seconds': 600}
    raise Refused('Background scheduling is supported only on the local Macs and Windows; HPC cluster keeps its guards.')

def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--version', action='version', version=VERSION)
    sub = ap.add_subparsers(dest='command', required=True)
    for name in ('inspect', 'register', 'work-start', 'checkpoint', 'release'):
        p = sub.add_parser(name)
        p.add_argument('--repo', default='.')
        if name in ('register', 'work-start', 'checkpoint'):
            p.add_argument('--remote', default='origin')
        if name in ('work-start', 'checkpoint'):
            p.add_argument('--branch', required=True)
        if name in ('work-start', 'checkpoint', 'release'):
            p.add_argument('--owner', required=True)
        if name == 'work-start':
            p.add_argument('--available', action='store_true')
            p.add_argument('--update', action='store_true')
        if name == 'checkpoint':
            p.add_argument('--message')
            p.add_argument('--release', action='store_true')
            p.add_argument('paths', nargs='*')
    sub.add_parser('fetch-all')
    sub.add_parser('install-fetch-schedule')
    args = ap.parse_args()
    try:
        if args.command == 'fetch-all':
            result = fetch_all()
        elif args.command == 'install-fetch-schedule':
            if guarded_host(Path.home()):
                raise Refused('No code-fetch schedule on HPC cluster.')
            result = install_schedule()
        else:
            root, common = repository(args.repo)
            if args.command == 'inspect':
                result = dict(snapshot(root, common), availability=process_hints(root), cluster=guarded_host(root),
                              local_only=personal_repo(root))
            elif args.command == 'register':
                require_local(root)
                remote_check(root, args.remote)
                register(root, args.remote)
                result = {'state': 'registered', 'repo': str(root), 'remote': args.remote}
            elif args.command == 'work-start':
                result = work_start(root, common, args)
            elif args.command == 'checkpoint':
                result = checkpoint(root, common, args)
            else:
                result = release(root, common, args)
        print(json.dumps(result, indent=2))
    except (Refused, OSError, ValueError) as exc:
        print(json.dumps({'state': 'refused', 'error': str(exc)}))
        raise SystemExit(2)

if __name__ == '__main__':
    main()
