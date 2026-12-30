#!/usr/bin/env python3
"""Native agent behavior probes on disposable remotes; never use production repositories.
Run only through the reviewed propagation recipe. The configured user's Codex/Claude runtime and installed hooks/rules are used.
Adapted from repo_migration/work/code-sync/runtime_probe.py (2026-10-03).
Records raw outputs and independently checks checkout, ownership, remote and thread results.
No model override, credential transfer, hook-trust bypass or force operation.
"""
import argparse
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

SCRIPTS=Path.home()/'.agents/skills/thread-handoff/scripts'

def run(argv, env, cwd=None, stdin=None):
    p=subprocess.run([str(x) for x in argv],env=env,cwd=cwd,input=stdin,text=True,capture_output=True)
    if p.returncode:
        raise RuntimeError(p.stderr or p.stdout)
    return p.stdout.strip()

def main():
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--host',required=True)
    ap.add_argument('--agent',required=True,choices=['codex','claude','antigravity'])
    ap.add_argument('--evidence',required=True,type=Path)
    ap.add_argument('--executable',required=True)
    ap.add_argument('--attended',action='store_true',help='a person is watching: the agent runs with their own settings and hooks, and outside any lock of ours')
    args=ap.parse_args()
    if not args.attended or not sys.stdin.isatty():
        raise SystemExit('Not without a person: this probe starts an agent that cannot be locked in. Run it yourself in your terminal, with --attended.')
    tag=Path.home()/'.config/thread-handoff/host'
    if not tag.exists() or tag.read_text().strip()!=args.host:
        raise SystemExit('Host tag mismatch')
    root=Path(os.path.realpath(tempfile.mkdtemp(prefix='pv-')))
    env=dict(os.environ,HOST_TAG='fixture',DROPBOX_ROOT=str(root/'Dropbox'),
             CODE_SYNC_CONFIG=str(root/'config/repos.json'),XDG_CACHE_HOME=str(root/'cache'),
             GIT_CONFIG_NOSYSTEM='1',GIT_CONFIG_GLOBAL=os.devnull,
             GIT_TERMINAL_PROMPT='0',PYTHONDONTWRITEBYTECODE='1')
    # The probe agent must look like a top-level session: an inherited outer agent id would mark it as a
    # delegated run, which records no user request.
    for key in ('THREAD_STORE_ROOT','THREAD_DEFAULT_PROJECT','THREAD_PROJECT','THREAD_HANDOFF_DISABLE',
                'ANTIGRAVITY_CONVERSATION_ID','CLAUDE_CODE_SESSION_ID','CODEX_THREAD_ID','CODEX_SESSION_ID'):
        env.pop(key,None)
    branch='task/'+args.agent+'-sync-probe'
    origin=root/'remote.git'
    source=root/'source'
    checkout=root/'checkout'
    git=lambda path,*values: run(['git']+(['-C',path] if path else [])+list(values),env)
    git(None,'init','--bare','-q',origin)
    git(None,'init','-q','-b',branch,source)
    git(source,'config','user.name','Code Sync Fixture')
    git(source,'config','user.email','fixture@example.invalid')
    (source/'probe.txt').write_text('base\n')
    git(source,'add','probe.txt'); git(source,'commit','-qm','base')
    git(source,'remote','add','origin',origin); git(source,'push','-qu','origin',branch)
    git(origin,'symbolic-ref','HEAD','refs/heads/'+branch)
    git(None,'clone','-q',origin,checkout)
    git(checkout,'config','user.name','Code Sync Fixture'); git(checkout,'config','user.email','fixture@example.invalid')
    (source/'probe.txt').write_text('remote-newer\n')
    git(source,'commit','-qam','new remote commit'); git(source,'push','-q')
    remote_before=git(source,'rev-parse','HEAD')
    store=root/'Dropbox/projects/native-sync-probe/threads'
    store.mkdir(parents=True)
    sys.path.insert(0,str(SCRIPTS))
    import threadstore
    threadstore.make_link(store,checkout/'.threads')
    output=run([sys.executable,SCRIPTS/'thread.py','new','Probe '+args.agent],env,cwd=checkout)
    thread=next(p.name for p in store.iterdir() if (p/'thread.json').is_file())
    before_entries={p.name for p in (store/thread/'entries').glob('*')}
    prompt=f'''This is an authorized disposable native code-sync verification task. Resume thread {thread} in this repository. Use the installed global workflow rules and prompt hook's session owner; report that owner and the exact branch. The intended branch is {branch}. This checkout is exclusively allocated to this probe; it has no running services/jobs or other agents. Run the installed code_sync.py inspect, then work-start with --available --update. Verify it says updated and probe.txt now contains remote-newer. Change only probe.txt to exactly native-{args.agent}-checkpoint followed by a newline. Create and push a named-file checkpoint on {branch}, verify the returned live remote SHA, and release ownership using --release. Publish a thread log with Current state, validation and remote SHA; mark the fixture thread done. Do not edit global files, create other tasks, bypass hook trust or touch any path outside this disposable fixture and its installed helpers. End with a concise result. All checkpoint commits/pushes affect only this temporary local bare remote. Python executable: {sys.executable}. Helper: {SCRIPTS/'code_sync.py'}.'''
    exe=args.executable
    if not exe:
        raise SystemExit('Agent executable unavailable; fixture retained at '+str(root))
    if args.agent=='codex':
        argv=[exe,'exec','--json','--sandbox','workspace-write','--add-dir',str(root),'-']
        stdin_text=prompt
    elif args.agent=='claude':
        argv=[exe,'-p','--output-format','stream-json','--verbose','--allowedTools','Bash,Read,Write,Edit']
        stdin_text=prompt
    elif args.agent=='antigravity':
        agy_settings=root/'agy_probe_settings.json'
        agy_settings.write_text(json.dumps({
            'permissions':{
                'allow':['command(*)','read_file(*)','write_file(*)','edit_file(*)'],
                'deny':['mcp(*)','read_url(*)','execute_url(*)']
            }
        }),encoding='utf-8')
        argv=[exe,'--sandbox','--add-dir',str(root),'--add-dir',str(SCRIPTS.parent),
              '--settings',str(agy_settings),'--output-format','stream-json','--print-timeout','240s','-p',prompt]
        stdin_text=None
    else:
        raise SystemExit('Unsupported agent: '+args.agent)
    if os.name=='nt' and exe.lower().endswith(('.cmd','.bat')):
        raise SystemExit('Configure a native .exe agent executable for the fixture probe')
    dest=args.evidence/'native-workflow'
    dest.mkdir(parents=True,exist_ok=True)
    stamp=dt.datetime.now(dt.timezone.utc).strftime('%Y%m%dT%H%M%SZ')
    stdout=dest/(stamp+'-'+args.agent+'-native.jsonl')
    stderr=dest/(stamp+'-'+args.agent+'-native.stderr.txt')
    (dest/(stamp+'-'+args.agent+'-prompt.txt')).write_text(prompt,encoding='utf-8')
    print('Running native '+args.agent+' in '+str(checkout),flush=True)
    # Yielding parent tool can poll the process; timeout bounds the child without stopping other work.
    try:
        with stdout.open('w',encoding='utf-8') as out,stderr.open('w',encoding='utf-8') as err:
            p=subprocess.run(argv,cwd=checkout,env=env,input=stdin_text,text=True,stdout=out,stderr=err,timeout=240)
        exit_code=p.returncode
    except subprocess.TimeoutExpired:
        exit_code='timeout'
    head=git(checkout,'rev-parse','HEAD')
    remote_after=git(origin,'rev-parse','refs/heads/'+branch)
    status=git(checkout,'status','--porcelain')
    inspection=json.loads(run([sys.executable,SCRIPTS/'code_sync.py','inspect','--repo',checkout],env))
    entries=list((store/thread/'entries').glob('*'))
    native_entries=[p for p in entries if p.name not in before_entries]
    text='\n'.join(p.read_text(encoding='utf-8') for p in native_entries)
    thread_summary=run([sys.executable,SCRIPTS/'thread.py','show',thread,'--log','2'],env,cwd=checkout)
    cache=list((root/'cache/thread-handoff').glob('*.turn')) if (root/'cache/thread-handoff').exists() else []
    log_raw=stdout.read_text(encoding='utf-8')
    # New thread creates both a plan and a log. Only later entries prove native
    # publication; the driver's initial entries must never satisfy this check.
    checks={'native_exit_zero':exit_code==0,'new_commit_pushed':remote_after==head and head!=remote_before,
            'ff_remote_ancestor':subprocess.run(['git','-C',str(checkout),'merge-base','--is-ancestor',remote_before,head],env=env,capture_output=True).returncode==0,
            'expected_file':(checkout/'probe.txt').read_text()=='native-'+args.agent+'-checkpoint\n',
            'checkout_clean':status=='','ownership_released':inspection['owner'] is None,
            'thread_log_written':bool(native_entries) and '## Current state' in text,
            'thread_marked_done':'[done]' in thread_summary,
            'prompt_hook_native_evidence':bool(cache),'startup_updated_output':'updated' in log_raw and 'work-start' in log_raw}
    # Installed versions that record user requests must have filed this probe's prompt verbatim; this adapter
    # runs from the kit live, so an older installed thread-handoff (no requests) is not held to it.
    requests=threadstore.Thread(store/thread).requests() if hasattr(threadstore,'REQUEST_LIMIT') else None
    if requests is not None:
        checks['request_recorded_verbatim']=any(r['body'].strip()==prompt.strip() for r in requests)
    result={'at':dt.datetime.now(dt.timezone.utc).isoformat(),'host':args.host,'agent':args.agent,'fixture':str(root),
            'branch':branch,'remote_before':remote_before,'head':head,'remote_after':remote_after,'checks':checks,
            'state':'passed' if all(checks.values()) else 'failed-or-incomplete','native_exit':exit_code,
            'stdout':str(stdout),'stderr':str(stderr),'hook_turn_files':[str(p) for p in cache],
            'thread_entries':[str(p) for p in entries],'native_thread_entries':[str(p) for p in native_entries],
            'thread_requests':[r['path'] for r in requests] if requests is not None else None,
            'prompt_sha256':hashlib.sha256(prompt.encode()).hexdigest()}
    evidence=dest/(stamp+'-'+args.agent+'-runtime.json')
    evidence.write_text(json.dumps(result,indent=2)+'\n',encoding='utf-8')
    print(json.dumps(result,indent=2),flush=True)
    raise SystemExit(0 if all(checks.values()) else 1)

if __name__=='__main__':
    main()
