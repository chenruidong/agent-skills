"""Personal iCloud routing, frozen legacy reads, hooks and local Git ownership/checkpoints."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / 'scripts'
sys.path.insert(0, str(SCRIPTS))
import threadstore as ts


class IcloudLocal(unittest.TestCase):
    def setUp(self):
        self.temp = Path(tempfile.mkdtemp(prefix='icl-', dir='/tmp' if Path('/tmp').is_dir() else None)).resolve()
        self.home = self.temp / 'h'
        self.cloud = self.home / 'Library/Mobile Documents/com~apple~CloudDocs'
        self.repo = self.cloud / 'app'
        self.repo.mkdir(parents=True)
        self.work = self.temp / 'Dropbox'
        (self.work / 'projects/work/threads').mkdir(parents=True)
        self.env_backup = dict(os.environ)
        os.environ.update(HOME=str(self.home), USERPROFILE=str(self.home), HOST_TAG='fixture',
                          DROPBOX_ROOT=str(self.work), XDG_CACHE_HOME=str(self.temp/'cache'),
                          CODE_SYNC_CONFIG=str(self.temp/'config/repos.json'),
                          GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull)
        for name in ('THREAD_PROJECT', 'THREAD_STORE_ROOT', 'THREAD_DEFAULT_PROJECT', 'THREAD_HOST_TAG',
                     *(k for _, keys in ts.SESSION_FAMILIES for k in keys)):   # the chat running these tests
            os.environ.pop(name, None)
        self.git(self.repo, 'init', '-q', '-b', 'main')
        self.git(self.repo, 'config', 'user.name', 'Fixture')
        self.git(self.repo, 'config', 'user.email', 'fixture@example.invalid')
        (self.repo/'code.txt').write_text('base\n')
        (self.repo/'.gitignore').write_text('/.threads/\n')
        self.git(self.repo, 'add', 'code.txt', '.gitignore')
        self.git(self.repo, 'commit', '-qm', 'base')

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.env_backup)
        shutil.rmtree(self.temp, ignore_errors=True)

    def git(self, repo, *args):
        p = subprocess.run(['git', '-C', str(repo), *map(str, args)], capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stderr)
        return p.stdout.strip()

    def cli(self, script, *args, stdin=None, repo=None, ok=True):
        p = subprocess.run([sys.executable, str(SCRIPTS/script), *args], cwd=repo or self.repo,
                           input=stdin, capture_output=True, text=True)
        self.assertEqual(p.returncode == 0, ok, p.stdout+p.stderr)
        return p

    def hook(self, event, agent='codex', repo=None):
        data = dict(hook_event_name=event, session_id=agent, cwd=str(repo or self.repo))
        p = self.cli('thread_hook.py', stdin=json.dumps(data))
        return json.loads(p.stdout) if p.stdout else {}

    def test_personal_precedence_and_read_only_resolution(self):
        os.environ['THREAD_PROJECT'] = 'work'
        (self.repo/'.threads-project').write_text('work\n')
        with patch.object(ts, 'store_root', side_effect=AssertionError('work store must not be read')):
            st = ts.resolve_store(self.repo, 'fixture')
        self.assertEqual(st.path, self.repo/'.threads')
        self.assertTrue(st.local_only)
        self.assertFalse(st.path.exists())
        self.assertNotIn('catch-all', self.hook('UserPromptSubmit')['hookSpecificOutput']['additionalContext'])
        self.assertEqual(self.hook('Stop'), {})
        self.assertFalse(st.path.exists())

    def test_icloud_without_repo_stays_local(self):
        folder = self.cloud/'notes'
        folder.mkdir()
        st = ts.resolve_store(folder, 'fixture')
        self.assertEqual(st.path, folder/'.threads')
        self.assertTrue(st.local_only)

    def test_new_log_show_and_stop_for_both_agents(self):
        cfg = self.work/'agent-daily-log/config.json'
        cfg.parent.mkdir()
        cfg.write_text('{"repos": []}')
        for agent in ('codex', 'claude-code'):
            ctx = self.hook('UserPromptSubmit', agent)['hookSpecificOutput']['additionalContext']
            self.assertIn('Personal', ctx)
            self.assertNotIn('not in the daily log yet', ctx)
            self.assertNotIn('--update', ctx)
            out = self.cli('thread.py', 'new', 'Local', '--slug', agent).stdout
            tid = out.split('created thread: ', 1)[1].splitlines()[0]
            self.cli('thread.py', 'log', tid, stdin='- Local work.\n## Current state\n- Working on: local\n')
            view = json.loads(self.cli('thread.py', 'show', tid, '--json').stdout)
            self.assertEqual(view['current']['working on'], 'local')
            self.assertEqual(self.hook('Stop', agent), {})
        self.assertTrue((self.repo/'.threads/.local-only').is_file())
        self.assertEqual(list((self.work/'projects/work/threads').iterdir()), [])

    def test_legacy_files_remain_identical_and_append_is_readable(self):
        d = self.repo/'.threads/old'
        d.mkdir(parents=True)
        plan = '# Old\n| Status | active |\n## Goal\nKeep history\n'
        progress = '# Progress — Old\n## Current state\n- Working on: before\n## Log\n'
        (d/'plan.md').write_text(plan)
        (d/'progress.md').write_text(progress)
        self.assertEqual(ts.resolve_store(self.repo, 'fixture').find('old').view()['title'], 'Old')
        self.cli('thread.py', 'log', 'old', stdin='- Appended.\n## Current state\n- Working on: after\n')
        self.assertEqual((d/'plan.md').read_text(), plan)
        self.assertEqual((d/'progress.md').read_text(), progress)
        self.assertEqual(ts.Thread(d).view()['current']['working on'], 'after')
        self.assertTrue((self.repo/'.threads/.local-only').exists())

    def test_link_bind_and_existing_link_refuse_work_routing(self):
        self.cli('thread.py', 'link', 'work', ok=False)
        self.cli('thread.py', 'bind', 'work', ok=False)
        ts.make_link(self.work/'projects/work/threads', self.repo/'.threads')
        with self.assertRaises(ts.StoreError):
            ts.resolve_store(self.repo, 'fixture')
        self.cli('thread.py', 'new', 'unsafe', ok=False)
        self.assertEqual(list((self.work/'projects/work/threads').iterdir()), [])

    def test_external_worktree_uses_personal_main_repo(self):
        wt = self.temp/'wt'
        self.git(self.repo, 'worktree', 'add', '-qb', 'task/test', wt)
        st = ts.resolve_store(wt, 'fixture')
        self.assertEqual(st.path, self.repo/'.threads')
        self.assertTrue(st.local_only)
        out = self.cli('code_sync.py', 'work-start', '--repo', str(wt), '--branch', 'task/test',
                       '--owner', 'test', '--available', repo=wt)
        self.assertTrue(json.loads(out.stdout)['local_only'])

    def test_local_checkpoint_preserves_other_work_and_remote(self):
        remote = self.temp/'remote.git'
        self.git(self.repo, 'init', '--bare', '-q', remote)
        self.git(self.repo, 'remote', 'add', 'origin', remote)
        # A configured remote does not change the personal policy or get contacted.
        self.git(self.repo, 'remote', 'set-url', 'origin', self.temp/'missing.git')
        head = self.git(self.repo, 'rev-parse', 'HEAD')
        out = self.cli('code_sync.py', 'work-start', '--branch', 'main', '--owner', 'test', '--available', '--update')
        self.assertTrue(json.loads(out.stdout)['local_only'])
        self.assertFalse((self.temp/'config/repos.json').exists())
        (self.repo/'code.txt').write_text('personal\n')
        (self.repo/'other.txt').write_text('preserve\n')
        out = self.cli('code_sync.py', 'checkpoint', '--branch', 'main', '--owner', 'test',
                       '--message', 'local', '--', 'code.txt')
        data = json.loads(out.stdout)
        self.assertEqual(data['state'], 'committed-local')
        self.assertNotEqual(data['verified_local_head'], head)
        self.assertNotIn('verified_remote_head', data)
        self.assertEqual(self.git(self.repo, 'status', '--porcelain'), '?? other.txt')
        self.cli('code_sync.py', 'release', '--owner', 'test')
        self.assertIsNone(json.loads(self.cli('code_sync.py', 'inspect').stdout)['owner'])
        self.assertEqual(self.git(remote, 'for-each-ref', '--format=%(refname)'), '')

    def test_personal_safety_checks_and_background_skip(self):
        self.cli('code_sync.py', 'work-start', '--branch', 'main', '--owner', 'test', ok=False)
        self.cli('code_sync.py', 'work-start', '--branch', 'wrong', '--owner', 'test', '--available', ok=False)
        self.cli('code_sync.py', 'work-start', '--branch', 'main', '--owner', 'test', '--available')
        self.cli('code_sync.py', 'work-start', '--branch', 'main', '--owner', 'other', '--available', ok=False)
        (self.repo/'other.txt').write_text('staged\n')
        self.git(self.repo, 'add', 'other.txt')
        before = self.git(self.repo, 'diff', '--cached')
        self.cli('code_sync.py', 'checkpoint', '--branch', 'main', '--owner', 'test',
                 '--message', 'unsafe', '--', 'code.txt', ok=False)
        self.assertEqual(self.git(self.repo, 'diff', '--cached'), before)
        self.cli('code_sync.py', 'register', ok=False)
        cfg = self.temp/'config/repos.json'
        cfg.parent.mkdir()
        cfg.write_text(json.dumps({'repos': [{'path': str(self.repo), 'remote': 'origin'}]}))
        data = json.loads(self.cli('code_sync.py', 'fetch-all').stdout)
        self.assertEqual(data['repos'][0]['state'], 'skipped-local-only')

    def test_documents_requires_actual_icloud_metadata(self):
        docs = self.home/'Documents'
        docs.mkdir()
        def xattr(path, name):
            if Path(path) == docs and name == 'com.apple.file-provider-domain-id':
                return b'com.apple.CloudDocs.iCloudDriveFileProvider/fixture'
            return None
        with patch.object(ts.sys, 'platform', 'darwin'), patch.object(ts, '_icloud_xattr', side_effect=xattr):
            self.assertEqual(ts.icloud_scope(docs/'project'), docs)
            self.assertIsNone(ts.icloud_scope(self.home/'Desktop/project'))
        with patch.object(ts.sys, 'platform', 'darwin'), patch.object(ts, '_icloud_xattr', return_value=None):
            self.assertIsNone(ts.icloud_scope(docs/'project'))


if __name__ == '__main__':
    unittest.main()
