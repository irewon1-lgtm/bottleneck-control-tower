"""The candidate restore consumes only one immutable RSS snapshot and REST sidecars."""
import importlib.util
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys

import yaml

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / '.github/scripts/rss_state.py'
SPEC = importlib.util.spec_from_file_location('rss_state', SCRIPT)
rss_state = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(rss_state)


def test_actual_candidate_restore_avoids_unused_history_fetch(tmp_path):
    remote = tmp_path / 'remote'
    remote.mkdir()
    def git(cwd, *args):
        return subprocess.check_output(['git', *args], cwd=cwd, text=True).strip()
    git(remote, 'init', '-q', '-b', 'data')
    live = tmp_path / 'live.sqlite3'
    with sqlite3.connect(live) as db:
        db.execute('CREATE TABLE radar_items (name TEXT PRIMARY KEY)')
        db.execute("INSERT INTO radar_items VALUES ('prior')")
    for i in (1, 2):
        with sqlite3.connect(live) as db:
            db.execute('INSERT INTO radar_items VALUES (?)', (f'doc{i}',))
        state = rss_state.save(live, remote, str(i))
        git(remote, 'add', '-A')
        git(remote, '-c', 'user.name=test', '-c', 'user.email=test@example.invalid',
            'commit', '-qm', f'snapshot{i}')
    # A separate sidecar branch exists, but the checked sidecars are obtained
    # by GitHubTransport.read_at rather than by inspecting FETCH_HEAD.
    git(remote, 'branch', 'future-bottleneck-data')
    work = tmp_path / 'work'
    work.mkdir()
    git(work, 'init', '-q')
    git(work, 'remote', 'add', 'origin', remote.as_uri())
    scripts = work / '.github/scripts'
    scripts.mkdir(parents=True)
    shutil.copy2(SCRIPT, scripts / 'rss_state.py')
    stub = tmp_path / 'stub/bct'
    stub.mkdir(parents=True)
    (stub/'__init__.py').write_text('')
    (stub/'future_github.py').write_text(
        'from types import SimpleNamespace\n'
        'class GitHubTransport:\n'
        ' def __init__(self,*args): pass\n'
        ' def head(self): return "immutable-sidecar-head"\n'
        ' def read_at(self,name,head):\n'
        '  assert head=="immutable-sidecar-head"\n'
        '  return SimpleNamespace(document={"name":name,"head":head})\n')
    bin_dir=tmp_path/'bin'
    bin_dir.mkdir()
    trace=tmp_path/'git-log'
    real_git=shutil.which('git')
    wrapper=bin_dir/'git'
    wrapper.write_text('#!/bin/sh\n'
                       'printf "%s\\n" "$*" >> "'+str(trace)+'"\n'
                       'exec "'+real_git+'" "$@"\n')
    wrapper.chmod(0o755)
    # Isolate the real shell and stdlib RSS loader from the editable package
    # import hook; the approved REST boundary is a deterministic test stub.
    python_wrapper=bin_dir/'python'
    shim=tmp_path/'read_sidecar_test_shim.py'
    shim.write_text(f'import sys\nsys.path.insert(0, {str(stub.parent)!r})\nexec(compile(sys.stdin.read(), "<stdin>", "exec"))\n')
    python_wrapper.write_text('#!/bin/sh\n'
        'if [ "$1" = "-" ]; then\n'
        '  exec "'+sys.executable+'" -S "'+str(shim)+'"\n'
        'fi\nexec "'+sys.executable+'" -S "$@"\n')
    python_wrapper.chmod(0o755)
    runtime=tmp_path/'runtime'
    runtime.mkdir()
    env={**os.environ, 'PATH':str(bin_dir)+':'+str(Path(sys.executable).parent)+':'+os.environ['PATH'],
         'PYTHONPATH':str(stub), 'GITHUB_TOKEN':'local-test-only','GITHUB_REPOSITORY':'fixture/repo','RUNNER_TEMP':str(runtime)}
    workflow=yaml.safe_load((ROOT/'.github/workflows/future-bottleneck.yml').read_text())
    step=next(s for s in workflow['jobs']['candidates']['steps']
              if s.get('name')=='Read existing canonical database and prior candidate sidecar')
    subprocess.run(['bash','-e','-c',step['run']],cwd=work,env=env,check=True)
    assert rss_state.digest(runtime/'future.sqlite3')==state['sha256']
    assert rss_state.count_and_check(runtime/'future.sqlite3')==3
    for name in ('future-candidates.json','future-tracking.json'):
        assert json.loads((runtime/'future-output'/name).read_text())=={'name':name,'head':'immutable-sidecar-head'}
    fetches=[line for line in trace.read_text().splitlines() if line.startswith('fetch ')]
    assert fetches==['fetch --no-tags --depth=1 origin data']
    assert git(work,'rev-parse','--is-shallow-repository')=='true'


def test_collection_step_reuses_cache_for_all_publishes_then_removes_it(tmp_path):
    runtime = tmp_path / 'runner'
    root = runtime / 'future-output'
    root.mkdir(parents=True)
    (root / 'future-candidates.json').write_text(json.dumps({'summary': {'pending_due': 1}, 'results': {}}))
    (root / 'future-tracking.json').write_text('{}')
    database = runtime / 'future.sqlite3'
    database.write_bytes(b'fixture byte-for-byte')
    import hashlib
    (runtime / 'future-db.sha256').write_text(hashlib.sha256(database.read_bytes()).hexdigest() + '  ' + str(database) + '\n')
    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()
    trace = tmp_path / 'calls.jsonl'
    shim = tmp_path / 'shim.py'
    shim.write_text(
        'import json, os, pathlib, sys\n'
        'args=sys.argv[1:]\n'
        'if args[:2]==["-m","bct.future_github"]:\n'
        ' cache=pathlib.Path(args[args.index("--verified-cache-dir")+1])\n'
        ' assert cache.is_dir() and cache.stat().st_mode & 0o777==0o700\n'
        ' with open(os.environ["TRACE"],"a") as f:f.write(json.dumps(str(cache))+"\\n")\n'
        'elif args[:2]==["-m","bct.future_bottleneck"]:\n'
        ' pass\n'
        'else:os.execv(sys.executable,[sys.executable,*args])\n')
    wrapper = bin_dir / 'python'
    wrapper.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{shim}" "$@"\n')
    wrapper.chmod(0o755)
    workflow = yaml.safe_load((ROOT / '.github/workflows/future-bottleneck.yml').read_text())
    step = next(s for s in workflow['jobs']['candidates']['steps'] if s.get('name') == 'Publish candidate sidecar only')
    env = {**os.environ, 'PATH':str(bin_dir)+':'+os.environ['PATH'], 'RUNNER_TEMP':str(runtime), 'TRACE':str(trace)}
    output = subprocess.check_output(['bash', '-e', '-c', step['run']], cwd=ROOT, env=env, text=True)
    cache_paths = [json.loads(line) for line in trace.read_text().splitlines()]
    assert len(cache_paths) == 3 and len(set(cache_paths)) == 1
    assert not Path(cache_paths[0]).exists()
    assert output.count('BCT_COLLECTION_PUBLISH_SECONDS=') == 3
