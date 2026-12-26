"""Actual saved review/version identities, synthetic terminal API envelope.

The envelope is deliberately synthetic to test the general contract. It is not
a claim that GitHub returned these exact check timestamps or ids.
"""
import json
from copy import deepcopy
from pathlib import Path

import pytest

from bct.future_store import LocalJSONTransport
from bct.future_worker import LOCK_ID, _runs
from bct.recovery_claim import recover_stopped_worker_lock

FIXTURE=Path(__file__).parent/'fixtures/host_loss_saved_versions_20261225.json'
REPO='owner/repo'
CHECK=45678
HOST_JOB=160226921903
BEGIN='2026-12-25T18:00:00Z'
READER='2026-12-25T18:40:00Z'
END='2026-12-25T19:36:26Z'

class TerminalHostLoss(LocalJSONTransport):
    def __init__(self):
        self.repository=REPO
        state=json.loads(FIXTURE.read_text())
        h=_runs(state)[LOCK_ID]['hosting_execution']
        self.run={ 'id':h['run_id'],'run_attempt':1,'head_sha':h['code_sha'],
                   'head_branch':'main','path':'.github/workflows/future-bottleneck.yml',
                   'status':'completed','conclusion':'failure'}
        self.job={'id':HOST_JOB,'name':'candidates','run_id':h['run_id'],'run_attempt':1,
                  'head_sha':h['code_sha'],'status':'completed','conclusion':'failure',
                  'started_at':BEGIN,'completed_at':END,
                  'check_run_url':f'https://api.github.com/repos/{REPO}/check-runs/{CHECK}',
                  'html_url':f'https://github.com/{REPO}/actions/runs/{h["run_id"]}/job/{HOST_JOB}',
                  'steps':[
                     {'number':10,'name':'Publish candidate sidecar only','status':'completed',
                      'conclusion':'success','started_at':BEGIN,'completed_at':READER},
                     {'number':11,'name':'Read FULL sources with pinned cost-zero CPU reader',
                      'status':'in_progress','conclusion':None,'started_at':READER,'completed_at':None},
                     *[{'number':n,'status':'pending','conclusion':None,'started_at':None,'completed_at':None}
                       for n in [12,13,14,27,28]]]}
        self.direct=deepcopy(self.job)
        self.check={'id':CHECK,'name':'candidates','head_sha':h['code_sha'],'status':'completed',
                    'conclusion':'failure','started_at':BEGIN,'completed_at':END,
                    'details_url':self.job['html_url'],'output':{'annotations_count':1}}
        self.annotations=[{'annotation_level':'failure','message':
                          'The hosted runner lost communication with the server. Additional diagnostic details.'}]
    def requester(self,method,suffix):
        assert method=='GET'
        if suffix==f'/actions/runs/{self.run["id"]}':return deepcopy(self.run)
        if suffix==f'/actions/runs/{self.run["id"]}/attempts/1/jobs?per_page=100':
            return {'total_count':1,'jobs':[deepcopy(self.job)]}
        if suffix==f'/actions/jobs/{HOST_JOB}':return deepcopy(self.direct)
        if suffix==f'/check-runs/{CHECK}':return deepcopy(self.check)
        if suffix==f'/check-runs/{CHECK}/annotations?per_page=100':return deepcopy(self.annotations)
        raise AssertionError(suffix)

def statefile(tmp_path):
    p=tmp_path/'tracking.json'; p.write_bytes(FIXTURE.read_bytes()); return p,json.loads(p.read_text())

def test_bound_host_loss_releases_only_mutex(tmp_path):
    p,before=statefile(tmp_path)
    result=recover_stopped_worker_lock(TerminalHostLoss(),p)
    after=json.loads(p.read_text()); runs=_runs(after)
    assert runs[LOCK_ID]['state']=='IDLE'
    assert after['reviews']==before['reviews'] and after['progress']==before['progress']
    assert all(runs[k]==v for k,v in _runs(before).items() if k!=LOCK_ID)
    proof=runs[result['recovery_id']]
    assert proof['batch_completion_claimed'] is False
    assert proof['host_reader_step']['status']=='in_progress'
    assert proof['host_reader_stop_proof']=='BOUND_TERMINAL_HOST_COMMUNICATION_LOSS'
    assert len(proof['saved_versions'])==5

@pytest.mark.parametrize('alter',[
    lambda h:h.check.update(status='in_progress'),
    lambda h:h.check.update(head_sha='0'*40),
    lambda h:h.check.update(details_url='https://github.com/owner/repo/actions/runs/1/job/1'),
    lambda h:h.check['output'].update(annotations_count=2),
    lambda h:h.annotations[0].update(message='Some other infrastructure problem.'),
    lambda h:h.annotations[0].update(annotation_level='warning'),
    lambda h:h.direct.update(check_run_url='https://evil.example/check-runs/45678'),
    lambda h:h.job['steps'][2].update(status='in_progress'),
    lambda h:h.direct.update(completed_at=None),
])
def test_bound_host_loss_ambiguous_proof_holds(tmp_path,alter):
    p,_=statefile(tmp_path); before=p.read_bytes(); h=TerminalHostLoss();alter(h)
    with pytest.raises(ValueError):recover_stopped_worker_lock(h,p)
    assert p.read_bytes()==before

@pytest.mark.parametrize('alter',[
    lambda d:d['runs'][1].update(state='RUNNING'),
    lambda d:d['runs'][1].update(estimated_cost_usd=1),
    lambda d:d['runs'][1].update(id='quick-version-'+'0'*32),
    lambda d:d['runs'][1].update(claimed_at='2026-12-25T18:01:00Z'),
    lambda d:next(iter(d['reviews'].values())).update(read_complete=False),
    lambda d:next(iter(d['reviews'].values())).update(read_end=0),
    lambda d:next(iter(d['reviews'].values())).update(disposition='INCOMPLETE'),
])
def test_bound_host_loss_unproven_versions_held(tmp_path,alter):
    p,d=statefile(tmp_path); alter(d); p.write_text(json.dumps(d)); before=p.read_bytes()
    with pytest.raises(ValueError):recover_stopped_worker_lock(TerminalHostLoss(),p)
    assert p.read_bytes()==before

def test_recovery_workflows_only_need_checks_read():
    root=Path(__file__).resolve().parents[1]/'.github/workflows'
    assert '  checks: read\n' in (root/'future-bottleneck.yml').read_text()
    assert '      checks: read\n' in (root/'bct-recovery.yml').read_text()
