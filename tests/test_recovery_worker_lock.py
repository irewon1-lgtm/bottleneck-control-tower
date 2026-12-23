"""A terminated hosted reader may leave the global claim locked after saving results."""
from copy import deepcopy
import json

import pytest

from bct.future_store import LocalJSONTransport, StoreConflict
from bct.future_worker import LOCK_ID, _runs, claim
from bct.recovery_claim import recover_stopped_worker_lock

OWNER = 'quick-worker-' + 'a'*32
HOST = {'run_id': 13, 'run_attempt': 1, 'code_sha': 'b'*40}
CLAIMED = '2026-12-23T07:00:01+00:00'
VERSION = 'quick-version-' + 'c'*32
REVIEW = 'auto-quick-' + 'd'*32
JOB = 23


class LocalWithHostedProof(LocalJSONTransport):
    def __init__(self, changes=None):
        self.run = {'id': 13, 'run_attempt': 1, 'head_sha': HOST['code_sha'],
                    'path': '.github/workflows/future-bottleneck.yml',
                    'head_branch': 'main', 'status': 'completed', 'conclusion': 'failure'}
        self.job = {'id': JOB, 'run_id': 13, 'run_attempt': 1,
                    'name': 'candidates', 'head_sha': HOST['code_sha'],
                    'status': 'completed', 'conclusion': 'failure',
                    'completed_at': '2026-12-23T07:10:00Z',
                    'steps': [{'name': 'Read FULL sources with pinned cost-zero CPU reader',
                               'status': 'completed', 'conclusion': 'cancelled',
                               'started_at': '2026-12-23T07:00:00Z',
                               'completed_at': '2026-12-23T07:05:00Z'}]}
        if changes:
            changes(self.run, self.job)

    def requester(self, method, suffix):
        assert method == 'GET'
        if suffix == '/actions/runs/13':
            return deepcopy(self.run)
        if suffix == '/actions/runs/13/attempts/1/jobs?per_page=100':
            return {'total_count': 1, 'jobs': [deepcopy(self.job)]}
        raise AssertionError(suffix)


def fixture(tmp_path, *, bound=True):
    lock = {'id': LOCK_ID, 'state': 'RUNNING', 'owner': OWNER, 'claimed_at': CLAIMED}
    if bound:
        lock['hosting_execution'] = HOST
    review = {'review_id': REVIEW, 'document_id': 'doc', 'body_sha256': 'e'*64,
              'read_start': 0, 'kind': 'quick', 'worker_provider': 'local-cpu', 'disposition': 'INCOMPLETE'}
    version = {'id': VERSION, 'run_id': OWNER, 'state': 'SUCCESS',
               'review_id': REVIEW, 'document_id': 'doc', 'body_sha256': 'e'*64,
               'read_start': 0, 'finished_at': '2026-12-23T07:02:00Z'}
    state = {'runs': [lock, version], 'reviews': {REVIEW: review}, 'progress': {'doc': {'resume_at': 20}}}
    path = tmp_path/'future-tracking.json'
    path.write_text(json.dumps(state))
    return path, state


def test_stopped_host_releases_only_global_lock_and_preserves_exact_saved_records(tmp_path):
    path, before = fixture(tmp_path)
    saved = recover_stopped_worker_lock(LocalWithHostedProof(), path)
    after = json.loads(path.read_text())
    runs = _runs(after)
    assert runs[LOCK_ID]['state'] == 'IDLE'
    assert runs[VERSION] == _runs(before)[VERSION]
    assert after['reviews'] == before['reviews']
    assert after['progress'] == before['progress']
    receipt = runs[saved['recovery_id']]
    assert receipt['previous_claim'] == _runs(before)[LOCK_ID]
    assert receipt['host_job_id'] == JOB
    assert receipt['saved_versions'] == [VERSION]
    assert recover_stopped_worker_lock(LocalWithHostedProof(), path) is None


@pytest.mark.parametrize('change', [
    lambda r,j: r.update(status='in_progress'),
    lambda r,j: r.update(run_attempt=2),
    lambda r,j: j.update(status='in_progress'),
    lambda r,j: j.update(head_sha='bad'),
    lambda r,j: j['steps'][0].update(completed_at='2026-12-23T07:00:00Z'),
])
def test_unverified_execution_does_not_unlock(tmp_path, change):
    path, _ = fixture(tmp_path)
    before = path.read_bytes()
    with pytest.raises(ValueError):
        recover_stopped_worker_lock(LocalWithHostedProof(change), path)
    assert path.read_bytes() == before


@pytest.mark.parametrize('change', [
    lambda state: state['runs'][1].update(state='RUNNING'),
    lambda state: state['reviews'].clear(),
    lambda state: state['runs'][1].update(finished_at='2026-12-23T07:06:00Z'),
])
def test_uncertain_or_unlinked_result_keeps_lock(tmp_path, change):
    path, state = fixture(tmp_path)
    change(state)
    path.write_text(json.dumps(state))
    before = path.read_bytes()
    with pytest.raises(ValueError):
        recover_stopped_worker_lock(LocalWithHostedProof(), path)
    assert path.read_bytes() == before


def test_legacy_requires_exact_pinned_owner_and_finished_version_set(tmp_path):
    path, state = fixture(tmp_path, bound=False)
    legacy = {'owner': OWNER, 'claimed_at': CLAIMED, 'hosting_execution': HOST,
              'job_id': JOB, 'version_ids': [VERSION]}
    with pytest.raises(ValueError):
        recover_stopped_worker_lock(LocalWithHostedProof(), path)
    with pytest.raises(ValueError):
        recover_stopped_worker_lock(LocalWithHostedProof(), path,
                                    legacy={**legacy, 'version_ids': []})
    assert json.loads(path.read_text()) == state
    assert recover_stopped_worker_lock(LocalWithHostedProof(), path, legacy=legacy)['host_job_id'] == JOB


def test_changed_claim_conflict_never_overwrites_new_owner(tmp_path):
    path, before = fixture(tmp_path)
    class Concurrent(LocalWithHostedProof):
        def write(self, path, document, expected_sha):
            state = json.loads(path.read_text())
            state['runs'][0]['owner'] = 'another-worker'
            path.write_text(json.dumps(state))
            return super().write(path, document, expected_sha)
    with pytest.raises(StoreConflict):
        recover_stopped_worker_lock(Concurrent(), path)
    assert _runs(json.loads(path.read_text()))[LOCK_ID]['owner'] == 'another-worker'


def test_claim_records_execution_without_inheriting_old_binding(tmp_path):
    path, state = fixture(tmp_path)
    state['runs'][0]['state'] = 'IDLE'
    path.write_text(json.dumps(state))
    assert claim(LocalJSONTransport(), path, 'fresh', hosting_execution=HOST)
    assert _runs(json.loads(path.read_text()))[LOCK_ID]['hosting_execution'] == HOST
    state = json.loads(path.read_text())
    next(x for x in state['runs'] if x['id'] == LOCK_ID)['state'] = 'IDLE'
    path.write_text(json.dumps(state))
    assert claim(LocalJSONTransport(), path, 'local')
    assert _runs(json.loads(path.read_text()))[LOCK_ID]['hosting_execution'] == {'run_id': None, 'run_attempt': None, 'code_sha': None}
