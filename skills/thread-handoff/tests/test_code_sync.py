"""Behavioral safety tests using real temporary Git remotes/clones; no production checkouts."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

SCRIPT = Path(__file__).resolve().parents[1] / 'scripts/code_sync.py'
HOOK = SCRIPT.with_name('thread_hook.py')

class CodeSync(unittest.TestCase):
    def setUp(self):
        self.temp = Path(tempfile.mkdtemp(prefix='code-sync-'))
        self.env = dict(os.environ, CODE_SYNC_CONFIG=str(self.temp/'config/repos.json'),
                        HOST_TAG='fixture', XDG_CACHE_HOME=str(self.temp/'cache'), DROPBOX_ROOT=str(self.temp/'Dropbox'),
                        HOME=str(self.temp/'home'), USERPROFILE=str(self.temp/'home'),
                        GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull)
        (self.temp/'home').mkdir()
        self.remote = self.temp/'remote.git'
        self.a = self.temp/'source'
        self.b = self.temp/'destination'
        self.g(None, 'init', '--bare', '-q', self.remote)
        self.g(None, 'init', '-q', '-b', 'main', self.a)
        self.g(self.a, 'config', 'user.name', 'Fixture')
        self.g(self.a, 'config', 'user.email', 'fixture@example.invalid')
        (self.a/'code.txt').write_text('base\n')
        self.g(self.a, 'add', 'code.txt')
        self.g(self.a, 'commit', '-qm', 'base')
        self.g(self.a, 'remote', 'add', 'origin', self.remote)
        self.g(self.a, 'push', '-qu', 'origin', 'main')
        self.g(self.remote, 'symbolic-ref', 'HEAD', 'refs/heads/main')
        self.g(None, 'clone', '-q', self.remote, self.b)
        self.g(self.b, 'config', 'user.name', 'Fixture')
        self.g(self.b, 'config', 'user.email', 'fixture@example.invalid')
    def tearDown(self):
        shutil.rmtree(self.temp, ignore_errors=True)
    def g(self, root, *args):
        cmd=['git'] + (['-C', str(root)] if root else []) + [str(x) for x in args]
        p=subprocess.run(cmd, env=self.env, capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stderr)
        return p.stdout.strip()
    def call(self, command, *args, root=None, ok=True, env=None):
        argv=[sys.executable, str(SCRIPT), command]
        if command not in ('fetch-all',):
            argv += ['--repo', str(root or self.b)]
        p=subprocess.run(argv+list(args), env=env or self.env, capture_output=True, text=True)
        self.assertEqual(p.returncode, 0 if ok else 2, p.stdout+p.stderr)
        return json.loads(p.stdout)
    def start(self, branch='main', owner='codex', root=None, ok=True):
        return self.call('work-start', '--branch', branch, '--owner', owner, '--available', '--update', root=root, ok=ok)
    def advance(self):
        (self.a/'code.txt').write_text('remote newer\n')
        self.g(self.a, 'commit', '-qam', 'advance')
        self.g(self.a, 'push', '-q')
    def test_fetch_does_not_update_checkout_then_checked_ff(self):
        self.advance()
        head=self.g(self.b, 'rev-parse', 'HEAD')
        self.call('register')
        result=self.call('fetch-all')
        self.assertTrue(result['repos'][0]['head_unchanged'])
        self.assertEqual(self.g(self.b, 'rev-parse', 'HEAD'), head)
        self.assertEqual((self.b/'code.txt').read_text(), 'base\n')
        self.assertEqual(self.start()['state'], 'updated')
        self.assertEqual((self.b/'code.txt').read_text(), 'remote newer\n')
    def test_availability_required_and_branch_mismatch(self):
        self.call('work-start', '--branch', 'main', '--owner', 'x', '--update', ok=False)
        self.assertIn('Intended branch', self.start(branch='task/other', ok=False)['error'])
    def test_busy_owner_and_same_owner_no_midtask_pull(self):
        self.start()
        self.advance()
        self.assertIn('busy', self.start(owner='claude', ok=False)['error'])
        self.assertEqual(self.start()['state'], 'already-owned')
        self.assertEqual((self.b/'code.txt').read_text(), 'base\n')
    def test_dirty_and_staged_preserved(self):
        (self.b/'code.txt').write_text('local\n')
        self.g(self.b, 'add', 'code.txt')
        index=self.g(self.b, 'diff', '--cached')
        self.advance()
        self.assertEqual(self.start()['state'], 'dirty-preserved')
        self.assertEqual(self.g(self.b, 'diff', '--cached'), index)
        self.assertEqual((self.b/'code.txt').read_text(), 'local\n')
    def test_divergence_preserved(self):
        (self.b/'local.txt').write_text('local')
        self.g(self.b, 'add', 'local.txt')
        self.g(self.b, 'commit', '-qm', 'local')
        head=self.g(self.b, 'rev-parse', 'HEAD')
        self.advance()
        self.assertIn('Diverged', self.start(ok=False)['error'])
        self.assertEqual(self.g(self.b, 'rev-parse', 'HEAD'), head)
    def test_ignored_file_not_overwritten(self):
        self.g(self.b, 'config', 'core.excludesFile', str(self.temp/'ignore'))
        (self.temp/'ignore').write_text('collision.txt\n')
        (self.b/'collision.txt').write_text('valuable ignored local')
        (self.a/'collision.txt').write_text('incoming')
        self.g(self.a, 'add', 'collision.txt')
        self.g(self.a, 'commit', '-qm', 'collision')
        self.g(self.a, 'push', '-q')
        self.start(ok=False)
        self.assertEqual((self.b/'collision.txt').read_text(), 'valuable ignored local')
    def test_upstream_wrong_branch_refuses(self):
        self.g(self.b, 'switch', '-qc', 'task/one')
        self.g(self.b, 'branch', '--set-upstream-to', 'origin/main')
        self.assertIn('Upstream', self.start(branch='task/one', ok=False)['error'])
    def test_fetch_failure_no_lease(self):
        self.g(self.b, 'remote', 'set-url', 'origin', str(self.temp/'missing.git'))
        self.start(ok=False)
        self.assertIsNone(self.call('inspect')['owner'])
    def test_push_named_task_checkpoint_preserves_unlisted_work(self):
        self.g(self.b, 'switch', '-qc', 'task/test')
        self.start(branch='task/test')
        (self.b/'code.txt').write_text('task checkpoint\n')
        (self.b/'unrelated.txt').write_text('untouched')
        out=self.call('checkpoint', '--branch', 'task/test', '--owner', 'codex', '--message', 'checkpoint', '--', 'code.txt')
        self.assertEqual(out['state'], 'pushed')
        self.assertEqual(self.g(self.remote, 'rev-parse', 'refs/heads/task/test'), out['head'])
        self.assertEqual(self.g(self.b, 'status', '--porcelain'), '?? unrelated.txt')
        self.assertEqual(self.g(self.remote, 'show', 'task/test:code.txt'), 'task checkpoint')
    def test_unrelated_staging_refuses_without_commit(self):
        self.g(self.b, 'switch', '-qc', 'task/test')
        self.start(branch='task/test')
        (self.b/'foreign.txt').write_text('foreign')
        self.g(self.b, 'add', 'foreign.txt')
        index=self.g(self.b, 'diff', '--cached')
        self.call('checkpoint', '--branch', 'task/test', '--owner', 'codex', '--message', 'x', '--', 'code.txt', ok=False)
        self.assertEqual(self.g(self.b, 'diff', '--cached'), index)
    def test_shared_branch_checkpoint_refused(self):
        self.start()
        self.assertIn('task/', self.call('checkpoint', '--branch', 'main', '--owner', 'codex', ok=False)['error'])
    def test_push_failure_keeps_local_commit_and_ownership(self):
        self.g(self.b, 'switch', '-qc', 'task/test')
        self.start(branch='task/test')
        self.g(self.b, 'remote', 'set-url', '--push', 'origin', str(self.temp/'missing.git'))
        (self.b/'code.txt').write_text('checkpoint')
        self.call('checkpoint', '--branch', 'task/test', '--owner', 'codex', '--message', 'x', '--', 'code.txt', ok=False)
        self.assertEqual(self.g(self.b, 'show', 'HEAD:code.txt'), 'checkpoint')
        self.assertIsNotNone(self.call('inspect')['owner'])
    def test_worktree_ownership_isolated(self):
        self.start()
        wt=self.temp/'second'
        self.g(self.b, 'worktree', 'add', '-qb', 'task/parallel', wt)
        out=self.start(branch='task/parallel', owner='claude', root=wt)
        self.assertEqual(out['owner']['owner'], 'claude')
        self.assertEqual(self.call('inspect')['owner']['owner'], 'codex')
    def test_release_exact_owner(self):
        self.start()
        self.call('release', '--owner', 'other', ok=False)
        self.call('release', '--owner', 'codex')
        self.assertIsNone(self.call('inspect')['owner'])
    def test_cluster_refuses_all_mutations(self):
        env=dict(self.env, HOST_TAG='hpc')
        self.assertIn('HPC cluster', self.call('work-start', '--branch', 'main', '--owner', 'x', '--available', '--update', env=env, ok=False)['error'])
        self.call('register', env=env, ok=False)
        self.assertIsNone(self.call('inspect')['owner'])
    def test_hook_works_without_store_for_both_agent_payloads(self):
        for agent in ('codex', 'claude-code'):
            p=subprocess.run([sys.executable, str(HOOK)], input=json.dumps({'hook_event_name':'UserPromptSubmit','cwd':str(self.b),'session_id':agent}), env=self.env, capture_output=True,text=True)
            out=json.loads(p.stdout)['hookSpecificOutput']['additionalContext']
            self.assertIn('[code-sync]', out)
            self.assertIn('--owner '+agent, out)
            self.assertIn('--branch <intended-branch>', out)

if __name__ == '__main__':
    unittest.main()
