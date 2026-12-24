"""Production orphan: terminal GitHub job with stale nonterminal step metadata."""
from copy import deepcopy
import json

import pytest

from bct.future_store import LocalJSONTransport
from bct.future_worker import LOCK_ID, _runs
from bct.recovery_claim import recover_stopped_worker_lock

HOST = {'run_id': 51523118039, 'run_attempt': 1,
        'code_sha': '811ba71d7d0cddf626983cf853d6290f9ff7eabc'}
OWNER = 'quick-worker-60a5b16c16ab4c048b68209e72542e86'
CLAIMED = '2026-12-24T07:09:16.165278+00:00'
JOB = 159231380814
VERSIONS = ['quick-version-'+v for v in ['aea0235fbdacb1b2a13084b269c0396f',
    '80acf5cac46d5de76765815b814840a8','0e06d1a8fd2cb1fd9c3f54ee852fa309',
    'ca8191d888a8258c801252b523c15a88','9286db14244daeae6893aad0b71fa866']]


class TerminalHost(LocalJSONTransport):
    def __init__(self):
        self.run = {'id': HOST['run_id'], 'run_attempt': 1, 'head_sha': HOST['code_sha'],
                    'path': '.github/workflows/future-bottleneck.yml', 'head_branch': 'main',
                    'status': 'completed', 'conclusion': 'failure'}
        self.job = {'id': JOB, 'run_id': HOST['run_id'], 'run_attempt': 1, 'name': 'candidates',
                    'head_sha': HOST['code_sha'], 'status': 'completed', 'conclusion': 'failure',
                    'started_at': '2026-12-24T06:04:13Z', 'completed_at': '2026-12-24T08:05:21Z',
                    'steps': [
                        {'name': 'Publish candidate sidecar only', 'number': 10, 'status': 'completed',
                         'conclusion': 'success', 'started_at': '2026-12-24T06:31:34Z', 'completed_at': '2026-12-24T07:03:27Z'},
                        {'name': 'Read FULL sources with pinned cost-zero CPU reader', 'number': 11,
                         'status': 'in_progress', 'conclusion': None, 'started_at': '2026-12-24T07:03:27Z', 'completed_at': None},
                        *[{'name': name, 'number': n, 'status': 'pending', 'conclusion': None,
                           'started_at': None, 'completed_at': None} for n,name in [
                            (12,'Publish atomic operating queue'),(13,'Build source-free public candidate receipt'),
                            (14,'Run actions/upload-artifact@v4'),(27,'Post Run actions/setup-python@v5'),
                            (28,'Post Run actions/checkout@v4')]]]}
        self.direct = deepcopy(self.job)

    def requester(self, method, suffix):
        assert method == 'GET'
        if suffix == f'/actions/runs/{HOST["run_id"]}':
            return deepcopy(self.run)
        if suffix == f'/actions/runs/{HOST["run_id"]}/attempts/1/jobs?per_page=100':
            return {'total_count': 1, 'jobs': [deepcopy(self.job)]}
        if suffix == f'/actions/jobs/{JOB}':
            return deepcopy(self.direct)
        raise AssertionError(suffix)


def fixture(tmp_path):
    lock = {'id': LOCK_ID, 'state': 'RUNNING', 'owner': OWNER, 'claimed_at': CLAIMED,
            'hosting_execution': HOST}
    reviews, versions = {}, []
    for i, key in enumerate(VERSIONS):
        rid=f'auto-quick-{i}'; fields={'review_id': rid, 'document_id': f'doc{i}', 'body_sha256': 'e'*64, 'read_start': 0}
        reviews[rid] = {**fields, 'kind':'quick','worker_provider':'local-cpu','read_complete':True}
        versions.append({**fields,'id':key,'run_id':OWNER,'state':'SUCCESS','estimated_cost_usd':0.0,'finished_at':'2026-12-24T07:18:30Z'})
    data={'runs':[lock,*versions],'reviews':reviews,'progress':{'doc0':{'resume_at':20}}}
    path=tmp_path/'tracking.json';path.write_text(json.dumps(data));return path,data


def test_reviewed_exact_terminal_host_recovers_only_global_mutex(tmp_path):
    p, before=fixture(tmp_path)
    result=recover_stopped_worker_lock(TerminalHost(),p)
    after=json.loads(p.read_text()); runs=_runs(after)
    assert runs[LOCK_ID]['state']=='IDLE'
    assert after['reviews']==before['reviews'] and after['progress']==before['progress']
    assert all(runs[k]==_runs(before)[k] for k in VERSIONS)
    proof=runs[result['recovery_id']]
    assert proof['host_reader_step']['status']=='in_progress'  # No fabricated step completion.
    assert proof['host_reader_stop_proof']=='EXACT_TERMINAL_JOB_STALE_STEP'
    assert proof['batch_completion_claimed'] is False
    assert sorted(proof['saved_versions'])==sorted(VERSIONS)
    assert recover_stopped_worker_lock(TerminalHost(),p) is None


@pytest.mark.parametrize('alter',[
    lambda h: h.run.update(status='in_progress'),
    lambda h: h.run.update(run_attempt=2),
    lambda h: h.job.update(completed_at=None),
    lambda h: h.direct.update(status='in_progress'),
    lambda h: h.direct.update(head_sha='f'*40),
    lambda h: h.direct['steps'][1].update(started_at='2026-12-24T07:03:28Z'),
    lambda h: h.job['steps'][2].update(status='completed',conclusion='success'),
    lambda h: h.direct['steps'][2].update(status='in_progress'),
])
def test_inconsistent_terminal_proof_does_not_unlock(tmp_path,alter):
    p,_=fixture(tmp_path);before=p.read_bytes();host=TerminalHost();alter(host)
    with pytest.raises(ValueError):recover_stopped_worker_lock(host,p)
    assert p.read_bytes()==before


@pytest.mark.parametrize('alter',[
    lambda d: d['runs'][0].update(owner='quick-worker-'+'0'*32),
    lambda d: d['runs'][0].update(claimed_at='2026-12-24T07:09:17Z'),
    lambda d: d['runs'].pop(),
    lambda d: d['runs'][1].update(state='RUNNING'),
    lambda d: d['runs'][1].update(finished_at='2026-12-24T08:05:22Z'),
    lambda d: d['reviews'].clear(),
    lambda d: d['reviews']['auto-quick-0'].update(read_complete=False),
])
def test_unproven_owner_or_versions_do_not_unlock(tmp_path,alter):
    p,d=fixture(tmp_path);alter(d);p.write_text(json.dumps(d));before=p.read_bytes()
    with pytest.raises(ValueError):recover_stopped_worker_lock(TerminalHost(),p)
    assert p.read_bytes()==before
