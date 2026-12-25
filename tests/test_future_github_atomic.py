"""Publication failures cannot expose partial generations or discard a writer."""
import base64
import hashlib
import io
import json
from urllib.parse import unquote

import pytest

from bct import future_github as storage
from bct.future_store import StoreConflict, store_patch

PATH = 'future-candidates.json'


class GitRemote:
    def __init__(self, document):
        self.blobs = {}
        self.trees = {'t0': {PATH: self.blob(storage._raw(document)), 'keep.txt': self.blob(b'keep')}}
        self.commits = {'c0': {'tree': {'sha': 't0'}, 'parents': []}}
        self.head = 'c0'
        self.calls = []
        self.fail = None
        self.race = False
        self.corrupt = False

    def blob(self, raw):
        sha = hashlib.sha1(f'blob {len(raw)}\0'.encode() + raw).hexdigest()
        self.blobs[sha] = raw
        return sha

    def request(self, method, suffix, payload=None):
        self.calls.append((method, suffix))
        if self.fail == (method, suffix):
            raise RuntimeError('injected service error')
        if method == 'GET' and suffix.startswith('/git/ref/'):
            return {'object': {'sha': self.head}}
        if method == 'GET' and suffix.startswith('/git/commits/'):
            return self.commits[suffix.rsplit('/', 1)[1]]
        if method == 'GET' and suffix.startswith('/git/trees/'):
            key = suffix.split('?', 1)[0].rsplit('/', 1)[1]
            return {'truncated': False, 'tree': [
                {'path': path, 'sha': sha, 'type': 'blob'}
                for path, sha in self.trees[key].items()]}
        if method == 'GET' and suffix.startswith('/contents/'):
            path, ref = suffix[len('/contents/'):].split('?ref=')
            sha = self.trees[self.commits[ref]['tree']['sha']][unquote(path)]
            return {'sha': sha, 'encoding': 'none'}
        if method == 'GET' and suffix.startswith('/git/blobs/'):
            sha = suffix.rsplit('/', 1)[1]
            raw = b'corruption' if self.corrupt else self.blobs[sha]
            return {'sha': sha, 'content': base64.b64encode(raw).decode()}
        if method == 'POST' and suffix == '/git/blobs':
            return {'sha': self.blob(base64.b64decode(payload['content']))}
        if method == 'POST' and suffix == '/git/trees':
            tree = dict(self.trees[payload['base_tree']])
            tree.update({e['path']: e['sha'] for e in payload['tree']})
            key = 't' + str(len(self.trees));self.trees[key] = tree
            return {'sha': key}
        if method == 'POST' and suffix == '/git/commits':
            key = 'c' + str(len(self.commits))
            self.commits[key] = {'tree': {'sha': payload['tree']}, 'parents': payload['parents']}
            if self.race:
                self.race = False
                self.commits['competitor'] = {'tree': {'sha': 't0'}, 'parents': [self.head]}
                self.head = 'competitor'
            return {'sha': key}
        if method == 'PATCH' and suffix.startswith('/git/refs/'):
            assert payload['force'] is False
            if self.commits[payload['sha']]['parents'] != [self.head]:
                raise StoreConflict('not fast-forward')
            self.head = payload['sha']
            return {'object': {'sha': self.head}}
        raise AssertionError((method, suffix))

    def transport(self):
        return storage.GitHubTransport('owner/repo', 'test', 'test-token', requester=self.request)


def test_atomic_roundtrip_reuses_unchanged_shards_and_one_ref_move(monkeypatch):
    monkeypatch.setattr(storage, 'MAX_REQUEST_BYTES', 6000)
    monkeypatch.setattr(storage, 'MAX_SHARD_BYTES', 2000)
    document = {'results': {str(i): {'id': str(i), 'data': 'x' * 700} for i in range(10)}}
    remote = GitRemote({});t = remote.transport()
    t.write(PATH, document, t.read(PATH).sha)
    assert t.read(PATH).document == document
    assert sum(m == 'PATCH' for m, _ in remote.calls) == 1
    prior_head = remote.head
    calls = len(remote.calls)
    document['results']['0']['data'] = 'y' * 700
    t.write(PATH, document, t.read(PATH).sha)
    assert t.read(PATH).document == document
    delta = remote.calls[calls:]
    assert sum(m == 'POST' and s == '/git/blobs' for m, s in delta) == 3
    assert sum(m == 'PATCH' for m, _ in delta) == 1
    assert remote.commits[remote.head]['parents'] == [prior_head]
    assert 'keep.txt' in remote.trees[remote.commits[remote.head]['tree']['sha']]
    calls = len(remote.calls);t.write(PATH, document, t.read(PATH).sha)
    assert not any(m in ('POST', 'PATCH', 'PUT') for m, _ in remote.calls[calls:])


def test_transport_read_keeps_verified_commit_during_transient_ref_lag():
    remote = GitRemote({});t = remote.transport()
    document = {'results': {'new': {'id': 'new'}}}
    t.write(PATH, document, t.read(PATH).sha)
    published = t.last_commit
    # Simulate an immediately repeated ref read returning the prior head.
    remote.head = 'c0'
    assert t.read(PATH).document == document
    assert t.read_at(PATH, published).document == document


def test_sequential_store_patches_use_verified_commit_during_ref_lag():
    remote = GitRemote({'notifications': {}})
    original = remote.request
    stale = []

    def request(method, suffix, payload=None):
        if method == 'GET' and suffix.startswith('/git/ref/') and stale:
            return {'object': {'sha': stale.pop(0)}}
        before = remote.head
        value = original(method, suffix, payload)
        if method == 'PATCH' and suffix.startswith('/git/refs/'):
            stale.extend([before, before])
        return value

    transport = storage.GitHubTransport(
        'owner/repo', 'test', 'test-token', requester=request)
    first = store_patch(transport, PATH, owner='notification',
                        patch={'notifications': {'n1': {'sent': True}}},
                        operation_id='n1')
    second = store_patch(transport, PATH, owner='notification',
                         patch={'notifications': {'n2': {'sent': True}}},
                         operation_id='n2')
    assert first.status == second.status == 'APPLIED'
    assert transport.read_at(PATH, remote.head).document['notifications'] == {
        'n1': {'sent': True}, 'n2': {'sent': True}}
    assert remote.commits[remote.head]['parents'] == ['c1']


def test_sequential_transport_still_rebases_a_real_competing_writer():
    remote = GitRemote({'notifications': {}})
    transport = remote.transport()
    first = store_patch(transport, PATH, owner='notification',
                        patch={'notifications': {'n1': {'sent': True}}},
                        operation_id='n1')
    assert first.status == 'APPLIED'
    # The competing writer starts from the current verified generation.
    remote.trees['t0'] = dict(remote.trees[remote.commits[remote.head]['tree']['sha']])
    remote.race = True
    second = store_patch(transport, PATH, owner='notification',
                         patch={'notifications': {'n2': {'sent': True}}},
                         operation_id='n2')
    assert second.status == 'APPLIED'
    assert transport.read_at(PATH, remote.head).document['notifications'] == {
        'n1': {'sent': True}, 'n2': {'sent': True}}


@pytest.mark.parametrize('endpoint', ['/git/blobs', '/git/trees', '/git/commits', '/git/refs/heads/test'])
def test_failed_stage_never_publishes_or_marks_saved(endpoint):
    remote = GitRemote({'results': {}, 'notifications': {'n': {'state': 'READY'}}})
    before = remote.head
    remote.fail = ('PATCH' if endpoint.startswith('/git/refs') else 'POST', endpoint)
    result = store_patch(remote.transport(), PATH, owner='notification',
                         patch={'notifications': {'n': {'state': 'SENT'}}}, operation_id='n')
    assert result.status == 'PENDING' and remote.head == before
    assert remote.transport().read(PATH).document['notifications']['n']['state'] == 'READY'


def test_concurrent_ref_move_is_rejected_and_preserving_rebase_succeeds():
    remote = GitRemote({'results': {}});t = remote.transport();remote.race = True
    old = t.read(PATH)
    with pytest.raises(StoreConflict):
        t.write(PATH, {'results': {}, 'summary': {'x': 1}}, old.sha)
    assert remote.head == 'competitor'
    result = store_patch(t, PATH, owner='collection', patch={'summary': {'x': 1}}, operation_id='ours')
    assert result.status == 'APPLIED'
    assert remote.commits[remote.head]['parents'] == ['competitor']


def test_corrupt_blob_never_publishes():
    remote = GitRemote({});t = remote.transport();old = t.read(PATH);remote.corrupt = True
    with pytest.raises(ValueError):
        t.write(PATH, {'results': {'new': {'id': 'new'}}}, old.sha)
    assert remote.head == 'c0'


def test_new_blobs_are_linked_and_verified_before_ref_move(monkeypatch):
    remote = GitRemote({})
    original = remote.request
    created = set()
    delays = []
    def request(method, suffix, payload=None):
        if method == 'GET' and suffix.startswith('/git/blobs/'):
            sha = suffix.rsplit('/', 1)[1]
            if sha in created:
                # GitHub can withhold unattached objects. Require a commit to
                # make them reachable, and model one propagation delay too.
                linked = any(sha in remote.trees[c['tree']['sha']].values()
                             for c in remote.commits.values())
                if not linked or sha not in delays:
                    delays.append(sha)
                    raise FileNotFoundError('object not visible')
        value = original(method, suffix, payload)
        if method == 'POST' and suffix == '/git/blobs':
            created.add(value['sha'])
        return value
    sleeps = []
    monkeypatch.setattr(storage.time, 'sleep', sleeps.append)
    t = storage.GitHubTransport('owner/repo', 'test', 'token', requester=request)
    before = t.read(PATH)
    document = {'results': {'new': {'id': 'new'}}}
    t.write(PATH, document, before.sha)
    assert t.read_at(PATH, remote.head).document == document
    commit_at = remote.calls.index(('POST', '/git/commits'))
    ref_at = remote.calls.index(('PATCH', '/git/refs/heads/test'))
    for sha in created:
        assert commit_at < remote.calls.index(('GET', '/git/blobs/' + sha)) < ref_at
    assert sleeps and all(delay == 1 for delay in sleeps)


def test_blob_service_retry_is_bounded_and_permission_failures_do_not_retry(monkeypatch):
    remote = GitRemote({})
    original = remote.request
    failed = False
    def request(method, suffix, payload=None):
        nonlocal failed
        if method == 'POST' and suffix == '/git/blobs' and not failed:
            failed = True
            raise storage.GitHubRequestError({'category': 'GITHUB_SERVICE_ERROR', 'status': 500})
        return original(method, suffix, payload)
    sleeps = []
    monkeypatch.setattr(storage.time, 'sleep', sleeps.append)
    t = storage.GitHubTransport('owner/repo', 'test', 'token', requester=request)
    t.write(PATH, {'results': {'new': {'id': 'new'}}}, t.read(PATH).sha)
    assert sleeps == [1] and len(t.retry_observations) == 1
    for category in ('ACCESS_DENIED', 'PRIMARY_RATE_LIMIT'):
        count = []
        def denied(*args):
            count.append(args)
            raise storage.GitHubRequestError({'category': category, 'status': 403})
        t = storage.GitHubTransport('owner/repo', 'test', 'token', requester=denied)
        with pytest.raises(storage.GitHubRequestError):
            t._create_verified_blob(b'new')
        assert len(count) == 1


def test_permanently_missing_linked_blob_never_moves_ref(monkeypatch):
    remote = GitRemote({})
    original = remote.request
    t = remote.transport()
    before = t.read(PATH)
    reads = []
    def request(method, suffix, payload=None):
        if method == 'GET' and suffix.startswith('/git/blobs/'):
            reads.append(suffix)
            raise FileNotFoundError('still absent')
        return original(method, suffix, payload)
    t.requester = request
    sleeps = []
    monkeypatch.setattr(storage.time, 'sleep', sleeps.append)
    with pytest.raises(FileNotFoundError):
        t.write(PATH, {'results': {'new': {'id': 'new'}}}, before.sha)
    assert len(reads) == 3 and sleeps == [1, 2]
    assert remote.head == 'c0'
    assert not any(method == 'PATCH' for method, _ in remote.calls)


@pytest.mark.parametrize('created_despite_error', [False, True])
def test_uncertain_branch_creation_is_reconciled_before_retry(monkeypatch, created_despite_error):
    seed = 'a' * 40
    heads = {}
    calls = []
    def request(method, suffix, payload=None):
        calls.append(method)
        if method == 'GET':
            if 'test' not in heads:
                raise FileNotFoundError('absent')
            return {'object': {'sha': heads['test']}}
        if calls.count('POST') == 1:
            if created_despite_error:
                heads['test'] = seed
            raise storage.GitHubRequestError({'category': 'GITHUB_SERVICE_ERROR', 'status': 500})
        heads['test'] = seed
        return {'object': {'sha': seed}}
    monkeypatch.setattr(storage.time, 'sleep', lambda _: None)
    t = storage.GitHubTransport('owner/repo', 'source', 'token', requester=request)
    assert t.create_branch('test', seed) == seed
    assert calls == (['GET', 'POST', 'GET'] if created_despite_error
                     else ['GET', 'POST', 'GET', 'POST'])
    heads['test'] = 'b' * 40
    with pytest.raises(StoreConflict):
        t.create_branch('test', seed)
    assert calls[-1] == 'GET'


def test_response_diagnostics_distinguish_missing_header_and_rate_limit():
    no_header = storage.error_details('PUT', '/contents/a', 403, {}, b'{"message":"Forbidden"}')
    assert no_header['category'] == 'UNCLASSIFIED'
    assert no_header['retry_after'] is None and no_header['retry_after_observed'] is False
    secondary = storage.error_details('POST', '/git/blobs', 403,
        {'Retry-After': '60', 'X-RateLimit-Remaining': '4999', 'X-GitHub-Request-Id': 'id-1'},
        b'{"message":"secondary rate limit"}')
    assert secondary['category'] == 'SECONDARY_RATE_LIMIT' and secondary['request_id'] == 'id-1'
    primary = storage.error_details('GET', '/contents/a', 403,
        {'X-RateLimit-Remaining': '0', 'X-RateLimit-Reset': '2000'}, b'{}')
    assert primary['category'] == 'PRIMARY_RATE_LIMIT'
    denied = storage.error_details('PUT', '/contents/a', 403, {},
        b'{"message":"Resource not accessible by integration; token secret"}')
    assert denied['category'] == 'ACCESS_DENIED' and 'secret' not in json.dumps(denied)


def test_repository_dispatch_204_is_an_acknowledged_success(monkeypatch):
    class NoContent(io.BytesIO):
        status = 204

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(storage, 'urlopen', lambda *args, **kwargs: NoContent(b''))
    transport = storage.GitHubTransport('owner/repository', 'future-bottleneck-data', 'token')
    assert transport._request('POST', '/dispatches', {'event_type': 'bct'}) == {}


def dual_remote():
    remote=GitRemote({'results':{}})
    remote.trees['t0']['future-tracking.json']=remote.blob(storage._raw({'reviews':{}}))
    return remote


def test_restart_and_overlapping_writer_probe_preserves_both_roots():
    from bct.recovery_storage_probe import verify_atomic_recovery
    remote = dual_remote()
    transport = storage.GitHubTransport('owner/repo', 'ops/bct-storage-probe-123',
                                       'test-token', requester=remote.request)
    receipt = verify_atomic_recovery(transport, '123')
    assert receipt['status'] == 'PASS' and receipt['idempotent_replay_mutations'] == 0
    assert transport.read(PATH).document['summary'] == {
        'competing_probe_writer': '123', 'atomic_recovery_probe': '123'}
    assert transport.read('future-tracking.json').document['reviews'] == {}
    assert receipt['unpublished_commit'] != receipt['recovery_commit']


def test_remote_fault_probe_refuses_production_branch():
    from bct.recovery_storage_probe import verify_atomic_recovery
    remote = dual_remote()
    transport = remote.transport()
    with pytest.raises(ValueError, match='dedicated test branch'):
        verify_atomic_recovery(transport, '123')
    assert not remote.calls


def test_restarted_probe_verifies_immutable_commit_and_waits_for_ref_visibility(monkeypatch):
    from bct import recovery_storage_probe as probe
    remote = dual_remote()
    original = remote.request
    delayed = []
    publications = 0
    def request(method, suffix, payload=None):
        nonlocal publications
        if method == 'GET' and suffix.startswith('/git/ref/') and delayed:
            return {'object': {'sha': delayed.pop(0)}}
        before = remote.head
        value = original(method, suffix, payload)
        if method == 'PATCH' and suffix.startswith('/git/refs/'):
            publications += 1
            if publications == 2:
                delayed.extend([before, before])
        return value
    slept = []
    monkeypatch.setattr(probe.time, 'sleep', slept.append)
    transport = storage.GitHubTransport('owner/repo', 'ops/bct-storage-probe-123',
                                       'test-token', requester=request)
    receipt = probe.verify_atomic_recovery(transport, '123')
    assert receipt['status'] == 'PASS' and receipt['immutable_generation_readback']
    assert receipt['recovery_commit'] == remote.head
    assert receipt['recovered_ref_observations'] == [
        receipt['competing_writer_commit'], receipt['competing_writer_commit'], remote.head]
    assert slept == [1, 2]
    assert receipt['idempotent_replay_mutations'] == 0
    assert publications == 2


def test_probe_visibility_deadline_and_unrelated_writer_do_not_retry_writes(monkeypatch):
    from bct import recovery_storage_probe as probe
    remote = dual_remote(); transport = remote.transport()
    with pytest.raises(StoreConflict, match='another writer'):
        probe.observe_published_head(transport, 'known', {'previous'})
    ticks = iter([0, 31])
    monkeypatch.setattr(probe.time, 'monotonic', lambda: next(ticks))
    with pytest.raises(TimeoutError, match='visibility still delayed'):
        probe.observe_published_head(transport, 'known', {'c0'})
    assert not any(method in ('POST', 'PATCH', 'PUT', 'DELETE') for method, _ in remote.calls)


def test_queue_projection_reads_one_immutable_generation_not_stale_mutable_ref():
    from bct.recovery_storage_probe import read_generation_at
    remote = dual_remote()
    transport = remote.transport()
    immutable = transport.head()
    original_read = transport.read
    transport.read = lambda path: (_ for _ in ()).throw(
        AssertionError('mutable ref must not be used for the repaired queue baseline'))
    generation = read_generation_at(transport, immutable)
    assert generation[PATH].document == original_read(PATH).document
    assert generation['future-tracking.json'].document == original_read('future-tracking.json').document


def test_readings_and_queue_publish_in_one_generation():
    remote=dual_remote();t=remote.transport()
    paths=(PATH,'future-tracking.json');expected={p:t.read(p).sha for p in paths}
    docs={PATH:{'results':{},'summary':{'completed':1}},'future-tracking.json':{'reviews':{'actual':{'read_end':100}}}}
    roots=t.write_many(docs,expected)
    assert {p:t.read(p).document for p in paths}==docs
    assert roots=={p:t.read(p).sha for p in paths}
    assert sum(m=='PATCH' for m,s in remote.calls)==1
    assert remote.commits[remote.head]['parents']==['c0']


def test_a_stale_tracking_snapshot_cannot_publish_fresh_queue():
    remote=dual_remote();t=remote.transport();expected={PATH:t.read(PATH).sha,'future-tracking.json':'stale'}
    with pytest.raises(StoreConflict):
        t.write_many({PATH:{'results':{},'summary':{'completed':1}},'future-tracking.json':{'reviews':{'r':1}}},expected)
    assert remote.head=='c0'
    assert not any(m in ('POST','PATCH') for m,s in remote.calls)


def test_multi_document_publication_failure_keeps_both_originals():
    remote=dual_remote();t=remote.transport();expected={p:t.read(p).sha for p in (PATH,'future-tracking.json')}
    remote.fail=('POST','/git/trees')
    with pytest.raises(RuntimeError):
        t.write_many({PATH:{'results':{},'summary':{'completed':1}},'future-tracking.json':{'reviews':{'r':1}}},expected)
    assert remote.head=='c0' and t.read(PATH).document=={'results':{}}
    assert t.read('future-tracking.json').document=={'reviews':{}}


@pytest.mark.parametrize(('temporary_failures', 'expected_status'), [
    (1, 'APPLIED'),
    (3, 'PENDING'),
])
def test_tiny_tree_422_retry_is_bounded_and_ref_move_remains_atomic(
        monkeypatch, temporary_failures, expected_status):
    remote = GitRemote({'notifications': {}})
    original = remote.request
    tree_attempts = []

    def flaky_tree(method, suffix, payload=None):
        if method == 'POST' and suffix == '/git/trees':
            tree_attempts.append(payload)
            if len(tree_attempts) <= temporary_failures:
                raise storage.GitHubRequestError({
                    'category': 'REQUEST_TOO_LARGE', 'status': 422,
                    'endpoint': '/git/trees',
                })
        return original(method, suffix, payload)

    sleeps = []
    monkeypatch.setattr(storage.time, 'sleep', sleeps.append)
    transport = storage.GitHubTransport(
        'owner/repo', 'test', 'test-token', requester=flaky_tree)
    result = store_patch(transport, PATH, owner='notification',
                         patch={'notifications': {'new': {'sent': True}}},
                         operation_id='tiny-tree-422')
    assert result.status == expected_status
    assert len(tree_attempts) == (2 if temporary_failures == 1 else 3)
    assert sleeps == ([1] if temporary_failures == 1 else [1, 2])
    assert all(payload == tree_attempts[0] for payload in tree_attempts)
    # Include the terminal failed attempt, even though it has no sleep.
    assert len(transport.retry_observations) == temporary_failures
    assert sum(method == 'PATCH' for method, _ in remote.calls) == (
        1 if expected_status == 'APPLIED' else 0)
    assert remote.head != 'c0' if expected_status == 'APPLIED' else remote.head == 'c0'
    assert remote.transport().read(PATH).document.get('notifications') == (
        {'new': {'sent': True}} if expected_status == 'APPLIED' else {})


@pytest.mark.parametrize(('status', 'category', 'is_large'), [
    (422, 'REQUEST_TOO_LARGE', True),
    (413, 'REQUEST_TOO_LARGE', False),
    (403, 'ACCESS_DENIED', False),
])
def test_tree_size_or_permission_errors_do_not_retry(
        monkeypatch, status, category, is_large):
    attempts = []
    def denied(method, suffix, payload=None):
        attempts.append((method, suffix))
        raise storage.GitHubRequestError({'category': category, 'status': status})
    sleeps = []
    monkeypatch.setattr(storage.time, 'sleep', sleeps.append)
    transport = storage.GitHubTransport(
        'owner/repo', 'test', 'test-token', requester=denied)
    entry = {'path': 'x' * (18000 if is_large else 1),
             'mode': '100644', 'type': 'blob', 'sha': 'a' * 40}
    with pytest.raises(storage.GitHubRequestError):
        transport._retry_object('POST', '/git/trees', {'base_tree': 't0', 'tree': [entry]})
    assert attempts == [('POST', '/git/trees')]
    assert not sleeps


def test_large_immutable_generation_is_not_redownloaded_on_second_pass():
    """An actual 136MiB set crosses the old 128MiB whole-cache eviction."""
    remote = GitRemote({})
    # Real byte strings exercise the same immutable SHA and base64 checks as
    # 49 production shards, while keeping the regression fixture smaller.
    blobs = [remote.blob(bytes([index]) * (8 * 1024 * 1024)) for index in range(17)]
    transport = remote.transport()
    for sha in blobs:
        assert transport._blob(sha) == remote.blobs[sha]
    first = sum(m == 'GET' and s.startswith('/git/blobs/') for m, s in remote.calls)
    for sha in blobs:
        assert transport._blob(sha) == remote.blobs[sha]
    second = sum(m == 'GET' and s.startswith('/git/blobs/') for m, s in remote.calls)
    assert first == len(blobs)
    assert second == first


def test_verified_disk_blob_corruption_fails_closed(monkeypatch):
    # Make a tiny fixture follow the production disk-cache path.
    monkeypatch.setattr(storage, 'BLOB_DISK_THRESHOLD', 1, raising=False)
    remote = GitRemote({})
    sha = remote.blob(b'immutable shard')
    transport = remote.transport()
    assert transport._blob(sha) == b'immutable shard'
    path = transport._verified_blob_disk_path(sha)
    path.write_bytes(b'corrupted data')
    with pytest.raises(ValueError, match='cached immutable blob SHA mismatch'):
        transport._blob(sha)


def test_verified_disk_cache_has_bounded_lru_storage(monkeypatch):
    monkeypatch.setattr(storage, 'BLOB_DISK_THRESHOLD', 1, raising=False)
    monkeypatch.setattr(storage, 'BLOB_DISK_CAPACITY', 12, raising=False)
    remote = GitRemote({})
    a, b, c = [remote.blob(bytes([i]) * 6) for i in range(3)]
    storage_transport = remote.transport()
    storage_transport._blob(a)
    storage_transport._blob(b)
    storage_transport._blob(a)  # a is now newer than b
    storage_transport._blob(c)
    assert storage_transport._verified_blob_disk_path(a).exists()
    assert not storage_transport._verified_blob_disk_path(b).exists()
    assert storage_transport._verified_blob_disk_path(c).exists()
    assert storage_transport._blob(b) == remote.blobs[b]


def test_disk_cache_unavailable_preserves_verified_memory_fallback(monkeypatch):
    monkeypatch.setattr(storage, 'BLOB_DISK_THRESHOLD', 1)
    remote = GitRemote({})
    sha = remote.blob(b'verified fallback')
    transport = remote.transport()
    def unavailable(*args):
        raise OSError('disk unavailable')
    monkeypatch.setattr(transport, '_cache_large_blob', unavailable)
    assert transport._blob(sha) == remote.blobs[sha]
    assert transport._blob(sha) == remote.blobs[sha]
    assert len([s for m,s in remote.calls if m == 'GET' and s.startswith('/git/blobs/')]) == 1


def test_oversized_display_is_chunked_with_one_verified_ref_move(monkeypatch):
    import gzip
    from bct.future_ui import display_blob
    monkeypatch.setattr(storage, 'MAX_REQUEST_BYTES', 6000)
    monkeypatch.setattr(storage, 'MAX_SHARD_BYTES', 4000)
    # Fixture is deliberately incompressible across distinct records, yet each
    # authoritative record fits well within the existing shard limit.
    document = {'results': {str(i): {'id': str(i), 'title': hashlib.sha512(str(i).encode()).hexdigest()}
                            for i in range(180)}}
    archive = display_blob(PATH, document, storage._sha(storage._raw(document)))
    assert len(json.dumps({'encoding': 'base64', 'content': base64.b64encode(archive).decode()})) > storage.MAX_REQUEST_BYTES
    remote = GitRemote({})
    original = remote.request
    def bounded(method, suffix, payload=None):
        if payload is not None and len(json.dumps(payload).encode()) > storage.MAX_REQUEST_BYTES:
            raise ValueError('request exceeds safe connection limit')
        return original(method, suffix, payload)
    t = storage.GitHubTransport('owner/repo', 'test', 'test-token', requester=bounded)
    t.write(PATH, document, t.read(PATH).sha)
    tree = remote.trees[remote.commits[remote.head]['tree']['sha']]
    root = json.loads(gzip.decompress(remote.blobs[tree['future-candidates.ui.json.gz']]))
    assert root['format'] == 'bct-sidecar-display-shards-v1'
    assembled = b''.join(remote.blobs[tree[p['path']]] for p in root['parts'])
    assert assembled == archive
    assert root['archive_sha256'] == hashlib.sha256(archive).hexdigest()
    assert t.read(PATH).document == document
    assert sum(m == 'PATCH' for m, _ in remote.calls) == 1


def test_separate_collection_transport_reuses_only_verified_run_private_blobs(tmp_path, monkeypatch):
    monkeypatch.setattr(storage, 'BLOB_DISK_THRESHOLD', 1)
    remote = GitRemote({})
    directory = tmp_path / 'private-verified'
    directory.mkdir(mode=0o700)
    blobs = [remote.blob(bytes([i]) * 70) for i in range(4)]
    # Separate instances model five separate CLI invocations, not one memory cache.
    for _ in range(5):
        transport = storage.GitHubTransport('owner/repo', 'test', 'test-token',
            requester=remote.request, verified_cache_dir=directory)
        for sha in blobs:
            assert transport._blob(sha) == remote.blobs[sha]
    assert sum(m == 'GET' and s.startswith('/git/blobs/') for m,s in remote.calls) == 4
    assert set(p.name for p in directory.iterdir()) == set(blobs)
    (directory / blobs[0]).write_bytes(b'not the verified bytes')
    transport = storage.GitHubTransport('owner/repo', 'test', 'test-token',
        requester=remote.request, verified_cache_dir=directory)
    with pytest.raises(ValueError, match='cached immutable blob SHA mismatch'):
        transport._blob(blobs[0])


def test_cross_process_cache_stays_bounded_and_rejects_symlinks(tmp_path, monkeypatch):
    monkeypatch.setattr(storage, 'BLOB_DISK_THRESHOLD', 1)
    monkeypatch.setattr(storage, 'BLOB_DISK_CAPACITY', 12)
    remote = GitRemote({})
    directory = tmp_path / 'private-verified'
    directory.mkdir(mode=0o700)
    a,b,c = [remote.blob(bytes([i]) * 6) for i in range(3)]
    first = storage.GitHubTransport('owner/repo', 'test', 'test-token',
        requester=remote.request, verified_cache_dir=directory)
    first._blob(a); first._blob(b)
    second = storage.GitHubTransport('owner/repo', 'test', 'test-token',
        requester=remote.request, verified_cache_dir=directory)
    second._blob(a); second._blob(c)
    assert {p.name for p in directory.iterdir()} == {a,c}
    assert sum(p.stat().st_size for p in directory.iterdir()) <= 12
    (directory / b).symlink_to(directory / a)
    with pytest.raises(ValueError, match='invalid private verified cache entry'):
        storage.GitHubTransport('owner/repo', 'test', 'test-token',
            requester=remote.request, verified_cache_dir=directory)


def test_commit_422_stops_without_ref_mutation_and_records_tree_diagnostic():
    remote = GitRemote({})
    original = remote.request

    def reject_commit(method, suffix, payload=None):
        if method == 'POST' and suffix == '/git/commits':
            raise storage.GitHubRequestError({'status': 422, 'category': 'UNCLASSIFIED'})
        return original(method, suffix, payload)

    t = storage.GitHubTransport('owner/repo', 'test', 'token', requester=reject_commit)
    snap = t.read(PATH)
    with pytest.raises(storage.GitHubRequestError) as exc:
        t.write(PATH, {'results': {'new': {'id': 'new'}}}, snap.sha)
    assert exc.value.details['staged_commit_entry_count'] == 2
    assert exc.value.details['staged_commit_parent'] is None  # fake IDs never logged
    assert exc.value.details['staged_commit_tree'] is None
    assert remote.head == 'c0' and not any(m == 'PATCH' for m, _ in remote.calls)
