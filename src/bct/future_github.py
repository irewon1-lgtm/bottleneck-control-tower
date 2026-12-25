"""Preserving sidecars: immutable blobs and one fast-forward publication."""
import argparse
import base64
import gzip
import hashlib
import json
import os
import stat
import tempfile
import time
from collections import OrderedDict
from pathlib import Path
from typing import Any
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import Request, urlopen

from .future_store import Snapshot, StoreConflict, store_patch
from .future_ui import display_blob


# The connection limits the JSON request, including base64 expansion, to 16MiB.
# Keep a margin for the envelope and never split an individual data item.
MAX_REQUEST_BYTES = 15 * 1024 * 1024
MAX_SHARD_BYTES = 10 * 1024 * 1024
MAX_DISPLAY_ARCHIVE_BYTES = 32 * 1024 * 1024
MAX_DISPLAY_PART_BYTES = 8 * 1024 * 1024
# Large immutable objects must survive a complete generation read without
# consuming the runner's memory. A collection step may share a private,
# temporary cache across its sequential CLI invocations; never publish it.
BLOB_DISK_THRESHOLD = 1024 * 1024
BLOB_DISK_CAPACITY = 1024 * 1024 * 1024
MANIFEST_FORMAT = 'bct-sharded-sidecar-v1'
ATOMIC_MANIFEST_FORMAT = 'bct-sharded-sidecar-v2'
SHARD_FORMAT = 'bct-json-shard-v1'


def _raw(document):
    return (json.dumps(document, ensure_ascii=False, indent=2, allow_nan=False) + '\n').encode()


def _sha(raw):
    return hashlib.sha256(raw).hexdigest()


def _payload(branch, raw, expected_sha):
    return {'branch': branch, 'sha': expected_sha, 'message': 'Persist v3.3 sidecar change',
            'content': base64.b64encode(raw).decode()}


def _shards(document):
    fields = []
    for field, value in document.items():
        kind = 'dict' if isinstance(value, dict) else 'list' if isinstance(value, list) else 'value'
        fields.append({'name': field, 'kind': kind})
    def items():
        # Serialize once while packing, without retaining a second full corpus
        # of individual encoded records alongside the finished shard bytes.
        for descriptor in fields:
            field, kind = descriptor['name'], descriptor['kind']
            value = document[field]
            entries = value.items() if kind == 'dict' else enumerate(value) if kind == 'list' else [(None, value)]
            for key, entry in entries:
                yield json.dumps({'field': field, 'key': key, 'value': entry},
                                 ensure_ascii=False, allow_nan=False, separators=(',', ':')).encode()
    prefix = ('{"format":"' + SHARD_FORMAT + '","items":[').encode()
    suffix = b']}\n'
    chunks = []
    current: list[bytes] = []
    size = len(prefix) + len(suffix)
    for item in items():
        if len(prefix) + len(item) + len(suffix) > MAX_SHARD_BYTES:
            raise ValueError('one data item exceeds the shard limit; source left unchanged')
        added = len(item) + bool(current)
        if size + added > MAX_SHARD_BYTES:
            chunks.append((prefix + b','.join(current) + suffix, len(current)))
            current, size, added = [], len(prefix) + len(suffix), len(item)
        current.append(item)
        size += added
    if current:
        chunks.append((prefix + b','.join(current) + suffix, len(current)))
    return fields, chunks


def assemble(manifest, load):
    """Verify immutable shard bytes and restore the original JSON object/order."""
    fields = manifest['fields']
    if len({f['name'] for f in fields}) != len(fields):
        raise ValueError('duplicate manifest field')
    restored: dict[str, Any] = {}
    counts = {}
    for field in fields:
        name, kind = field['name'], field['kind']
        if kind not in ('dict', 'list', 'value'):
            raise ValueError('unknown manifest field kind')
        restored[name] = {} if kind == 'dict' else [] if kind == 'list' else None
        counts[name] = 0
    kinds = {f['name']: f['kind'] for f in fields}
    for part in manifest['shards']:
        raw = load(part)
        if len(raw) > MAX_SHARD_BYTES or _sha(raw) != part['sha256']:
            raise ValueError('shard hash/size mismatch')
        value = json.loads(raw)
        if value.get('format') != SHARD_FORMAT or len(value['items']) != part['item_count']:
            raise ValueError('shard format/count mismatch')
        for item in value['items']:
            name, key = item['field'], item['key']
            kind = kinds[name]
            if kind == 'dict':
                if not isinstance(key, str) or key in restored[name]:
                    raise ValueError('duplicate/invalid shard record')
                restored[name][key] = item['value']
            elif kind == 'list':
                if type(key) is not int or key != len(restored[name]):
                    raise ValueError('out-of-order shard record')
                restored[name].append(item['value'])
            else:
                if key is not None or counts[name]:
                    raise ValueError('duplicate/invalid scalar')
                restored[name] = item['value']
            counts[name] += 1
    if (counts != manifest['item_counts'] or sum(counts.values()) != manifest['total_item_count']
            or _sha(_raw(restored)) != manifest['document_sha256']):
        raise ValueError('reconstructed document hash/count mismatch')
    return restored


class GitHubRequestError(RuntimeError):
    """Safe diagnostics; never retain credentials or an untrusted error body."""
    def __init__(self, details):
        self.details = details
        retry = details.get('retry_after')
        suffix = ' RETRY_AFTER=' + retry if retry and retry.isdigit() else ''
        super().__init__('GitHub request failed: ' + json.dumps(details, sort_keys=True) + suffix)


def error_details(method, suffix, status, headers, body):
    try:
        packet = json.loads(body)
        if not isinstance(packet, dict):
            packet = {}
        message = str(packet.get('message', '')).casefold()
    except (ValueError, UnicodeError):
        packet = {}
        message = ''
    h = {k.casefold(): str(v) for k, v in headers.items()}
    remaining = h.get('x-ratelimit-remaining')
    retry = h.get('retry-after')
    if 'accessible' in message or 'permission' in message or status == 401:
        category = 'ACCESS_DENIED'
    elif 'protected branch' in message or 'repository rule' in message:
        category = 'BRANCH_POLICY'
    elif status == 429 or remaining == '0':
        category = 'PRIMARY_RATE_LIMIT' if remaining == '0' else 'SECONDARY_RATE_LIMIT'
    elif 'secondary rate' in message or 'abuse' in message or (status == 403 and retry):
        category = 'SECONDARY_RATE_LIMIT'
    elif 'rate limit' in message:
        category = 'RATE_LIMIT'
    elif status == 413 or 'too large' in message:
        category = 'REQUEST_TOO_LARGE'
    elif status >= 500:
        category = 'GITHUB_SERVICE_ERROR'
    else:
        category = 'UNCLASSIFIED'
    # Restrict response values to safe characters and bounded lengths.
    safe = lambda v: ''.join(c for c in str(v or '') if c.isalnum() or c in '-_.:')[:128] or None
    details = {'method': method, 'endpoint': suffix.split('?', 1)[0], 'status': status,
            'category': category, 'retry_after': safe(retry),
            'retry_after_observed': retry is not None,
            'rate_remaining': safe(remaining), 'rate_reset': safe(h.get('x-ratelimit-reset')),
            'rate_resource': safe(h.get('x-ratelimit-resource')),
            'request_id': safe(h.get('x-github-request-id'))}
    # GitHub documents 422 as either validation failure or endpoint spam.
    # Capture only enumerated diagnostic values, never echo free-form bodies.
    if method == 'POST' and suffix == '/git/commits' and status == 422:
        message_kinds = {'validation failed': 'VALIDATION_FAILED',
                         'invalid request': 'INVALID_REQUEST',
                         'unprocessable entity': 'UNPROCESSABLE_ENTITY'}
        details['validation_message_kind'] = message_kinds.get(message, 'OTHER')
        allowlists = {'resource': {'Commit', 'GitCommit', 'Tree', 'Blob'},
                      'field': {'tree', 'parents', 'message', 'author', 'committer', 'signature', 'sha'},
                      'code': {'missing', 'missing_field', 'invalid', 'already_exists',
                               'unprocessable', 'custom', 'not_found'}}
        errors = packet.get('errors', [])
        details['validation_errors'] = [
            {key: (item[key] if isinstance(item.get(key), str) and item[key] in allowed
                   else 'OTHER') for key, allowed in allowlists.items()}
            for item in (errors[:8] if isinstance(errors, list) else [])
            if isinstance(item, dict)
        ]
    return details


class LegacyGitHubTransport:
    def __init__(self, repository, branch, token, *, requester=None):
        if not token:
            raise ValueError('GitHub token unavailable')
        if repository.count('/') != 1 or not branch:
            raise ValueError('repository and branch required')
        self.repository, self.branch, self.token = repository, branch, token
        self.requester = requester or self._request

    def _request(self, method, suffix, payload=None):
        headers = {'Authorization': 'Bearer ' + self.token,
                   'Accept': 'application/vnd.github+json', 'X-GitHub-Api-Version': '2022-11-28'}
        data = json.dumps(payload).encode() if payload is not None else None
        if data is not None and len(data) > MAX_REQUEST_BYTES:
            raise ValueError('request exceeds safe connection limit')
        request = Request('https://api.github.com/repos/' + self.repository + suffix,
                          data=data, headers=headers, method=method)
        try:
            with urlopen(request, timeout=30) as response:
                raw = response.read()
                # Successful GitHub endpoints such as repository_dispatch
                # intentionally return 204 No Content.  Treat that as an
                # acknowledged empty result instead of failing JSON decoding
                # after the external mutation has already happened.
                if not raw:
                    if response.status == 204:
                        return {}
                    raise ValueError('GitHub success response body unavailable')
                return json.loads(raw)
        except HTTPError as exc:
            if exc.code == 404 and method == 'GET':
                raise FileNotFoundError('GitHub GET object unavailable: ' + suffix.split('?', 1)[0]) from None
            if exc.code == 409 or (exc.code == 422 and method == 'PATCH' and suffix.startswith('/git/refs/')):
                raise StoreConflict('sidecar SHA changed') from None
            raise GitHubRequestError(error_details(method, suffix, exc.code,
                                                   exc.headers, exc.read(4096))) from None

    def _read_bytes(self, path):
        value = self.requester('GET', '/contents/' + quote(path) + '?ref=' + quote(self.branch, safe=''))
        blob_sha = value['sha']
        # Contents omits text over 1 MB. Read the immutable blob, never an
        # unpinned second branch read which could race another writer.
        if value.get('encoding') != 'base64':
            value = self.requester('GET', '/git/blobs/' + blob_sha)
        raw = base64.b64decode(value['content'])
        git_sha = hashlib.sha1(f'blob {len(raw)}\0'.encode() + raw).hexdigest()
        if git_sha != blob_sha:
            raise ValueError('GitHub content and SHA disagree')
        return raw, blob_sha

    def _read_blob_bytes(self, blob_sha):
        """Read a just-created immutable object without a second branch lookup."""
        value = self.requester('GET', '/git/blobs/' + blob_sha)
        raw = base64.b64decode(value['content'])
        actual = hashlib.sha1(f'blob {len(raw)}\0'.encode() + raw).hexdigest()
        if actual != blob_sha or value.get('sha') != blob_sha:
            raise ValueError('GitHub staged blob and SHA disagree')
        return raw

    def read(self, path):
        if path not in ('future-candidates.json', 'future-tracking.json'):
            raise ValueError('unapproved sidecar path')
        raw, blob_sha = self._read_bytes(path)
        document = json.loads(raw)
        if not isinstance(document, dict):
            raise ValueError('sidecar is not an object')
        if document.get('format') == MANIFEST_FORMAT:
            stem = path[:-5]
            for index, part in enumerate(document['shards'], 1):
                expected = f"{stem}.shards/{document['document_sha256']}/{stem}.part-{index:03d}.json"
                if part['path'] != expected:
                    raise ValueError('invalid shard path/order')
            def load(part):
                value = self.requester('GET', '/git/blobs/' + part['git_sha'])
                data = base64.b64decode(value['content'])
                actual = hashlib.sha1(f'blob {len(data)}\0'.encode() + data).hexdigest()
                if actual != part['git_sha'] or value['sha'] != actual:
                    raise ValueError('shard Git SHA mismatch')
                return data
            document = assemble(document, load)
        return Snapshot(document, blob_sha)

    def write(self, path, document, expected_sha):
        if path not in ('future-candidates.json', 'future-tracking.json'):
            raise ValueError('unapproved sidecar path')
        raw = _raw(document)
        payload = _payload(self.branch, raw, expected_sha)
        if len(json.dumps(payload).encode()) > MAX_REQUEST_BYTES:
            fields, chunks = _shards(document)  # Preflight every item before any remote write.
            stem, digest = path[:-5], _sha(raw)
            parts = []
            for index, (data, count) in enumerate(chunks, 1):
                name = f'{stem}.shards/{digest}/{stem}.part-{index:03d}.json'
                try:
                    saved, sha = self._read_bytes(name)
                    if saved != data:
                        raise ValueError('immutable staged shard differs')
                except FileNotFoundError:
                    staged = _payload(self.branch, data, None)
                    del staged['sha']
                    result = self.requester('PUT', '/contents/' + quote(name), staged)
                    sha = result['content']['sha']
                    saved = self._read_blob_bytes(sha)
                    if saved != data:
                        raise ValueError('shard readback mismatch')
                parts.append({'path': name, 'sha256': _sha(data), 'git_sha': sha, 'item_count': count})
            counts = {f['name']: len(document[f['name']]) if f['kind'] != 'value' else 1 for f in fields}
            manifest = {'format': MANIFEST_FORMAT, 'document_sha256': digest, 'fields': fields,
                        'shards': parts, 'item_counts': counts, 'total_item_count': sum(counts.values())}
            payload = _payload(self.branch, _raw(manifest), expected_sha)
            if len(json.dumps(payload).encode()) > MAX_REQUEST_BYTES:
                raise ValueError('manifest exceeds safe connection limit')
        # Only this final CAS publishes a generation and any SENT/operation markers.
        value = self.requester('PUT', '/contents/' + quote(path), payload)
        return value['content']['sha']


class GitHubTransport(LegacyGitHubTransport):
    """Reuse unchanged blobs; publish a verified generation with one ref move.

    A sibling commit cannot fast-forward over a concurrent writer. A changed
    ref is a conflict, requiring a fresh preserving merge, never a force push.
    The Contents writer above exists only to read/test the historical format.
    """
    def __init__(self, *args, verified_cache_dir: Path | None = None, **kwargs):
        super().__init__(*args, **kwargs)
        self._shared_verified_dir = verified_cache_dir
        self._verified_blobs: dict[str, bytes] = {}
        self._verified_blob_disk: tempfile.TemporaryDirectory[str] | None = None
        self._verified_blob_sizes: OrderedDict[str, int] = OrderedDict()
        self._verified_disk_bytes = 0
        if verified_cache_dir is not None:
            self._open_verified_cache(verified_cache_dir)
        self._immutable_roots: dict[tuple[str, str], tuple[bytes | None, str]] = {}
        self._staged_blobs: dict[str, bytes] = {}
        self.retry_observations: list[dict[str, Any]] = []
        self.last_commit = None

    def _retry_object(self, method, suffix, payload=None):
        # Blob and tree creation are content-addressed: retrying creates no
        # externally visible sidecar generation. Never retry commit/ref moves
        # here, and never retry a potentially oversized tree request.
        small_tree = (
            method == 'POST' and suffix == '/git/trees' and payload is not None
            and len(json.dumps(payload, separators=(',', ':')).encode()) <= 16 * 1024
        )
        for attempt in range(3):
            try:
                return self.requester(method, suffix, payload)
            except (FileNotFoundError, GitHubRequestError) as exc:
                # GitHub returned 422 REQUEST_TOO_LARGE for a tiny (~two-entry)
                # native-claim tree on run 43633905177. A fresh small-tree
                # POST succeeds against the same base tree. Permit two bounded
                # retries only for this anomalous, immutable-object case.
                # Persistent 422 still fails closed; no ref move is attempted.
                tiny_tree_422 = (
                    small_tree and isinstance(exc, GitHubRequestError)
                    and exc.details.get('status') == 422
                    and exc.details.get('category') == 'REQUEST_TOO_LARGE'
                )
                retryable = (isinstance(exc, FileNotFoundError) and method == 'GET'
                             or isinstance(exc, GitHubRequestError)
                             and exc.details.get('category') == 'GITHUB_SERVICE_ERROR'
                             or tiny_tree_422)
                self.retry_observations.append({'method': method, 'endpoint': suffix,
                    'attempt': attempt + 1, 'error_type': type(exc).__name__,
                    'details': exc.details if isinstance(exc, GitHubRequestError) else {'status': 404}})
                if not retryable or attempt == 2:
                    raise
                time.sleep(attempt + 1)

    def _read_blob_bytes(self, blob_sha):
        value = self._retry_object('GET', '/git/blobs/' + blob_sha)
        raw = base64.b64decode(value['content'])
        actual = hashlib.sha1(f'blob {len(raw)}\0'.encode() + raw).hexdigest()
        if actual != blob_sha or value.get('sha') != blob_sha:
            raise ValueError('GitHub staged blob and SHA disagree')
        return raw

    def _open_verified_cache(self, directory: Path):
        # Only a caller-owned, private, non-symlink directory is accepted.
        # The collection workflow creates a fresh one using mktemp and calls
        # this CLI sequentially. Every reused object is SHA-verified on read.
        info = directory.lstat()
        if (not stat.S_ISDIR(info.st_mode) or info.st_mode & 0o077
                or info.st_uid != os.getuid()):
            raise ValueError('private verified cache directory required')
        entries = []
        for path in directory.iterdir():
            meta = path.lstat()
            if (len(path.name) != 40 or any(c not in '0123456789abcdef' for c in path.name)
                    or not stat.S_ISREG(meta.st_mode) or meta.st_mode & 0o077
                    or meta.st_uid != info.st_uid or meta.st_nlink != 1
                    or not 0 < meta.st_size <= BLOB_DISK_CAPACITY):
                raise ValueError('invalid private verified cache entry')
            entries.append((meta.st_mtime_ns, path.name, meta.st_size))
        for _, sha, size in sorted(entries):
            self._verified_blob_sizes[sha] = size
            self._verified_disk_bytes += size
        if self._verified_disk_bytes > BLOB_DISK_CAPACITY:
            raise ValueError('private verified cache exceeds bounded capacity')

    def _verified_blob_disk_path(self, sha):
        if self._shared_verified_dir is not None:
            return self._shared_verified_dir / sha
        if self._verified_blob_disk is None:
            self._verified_blob_disk = tempfile.TemporaryDirectory(prefix='bct-verified-blobs-')
        return Path(self._verified_blob_disk.name) / sha

    def _cache_large_blob(self, sha, raw):
        # Bound total temporary storage, with true LRU eviction. Large cached
        # blobs have already passed the immutable Git SHA check on GET.
        while self._verified_disk_bytes + len(raw) > BLOB_DISK_CAPACITY and self._verified_blob_sizes:
            old_sha = next(iter(self._verified_blob_sizes))
            self._verified_blob_disk_path(old_sha).unlink(missing_ok=True)
            self._verified_disk_bytes -= self._verified_blob_sizes.pop(old_sha)
        path = self._verified_blob_disk_path(sha)
        if self._shared_verified_dir is not None:
            temporary = None
            try:
                with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
                    temporary = Path(handle.name)
                    handle.write(raw)
                temporary.replace(path)
            finally:
                if temporary is not None:
                    temporary.unlink(missing_ok=True)
        else:
            try:
                path.write_bytes(raw)
            except OSError:
                path.unlink(missing_ok=True)
                raise
        self._verified_blob_sizes[sha] = len(raw)
        self._verified_disk_bytes += len(raw)

    def _blob(self, sha):
        if sha in self._verified_blob_sizes:
            raw = self._verified_blob_disk_path(sha).read_bytes()
            actual = hashlib.sha1(f'blob {len(raw)}\0'.encode() + raw).hexdigest()
            if actual != sha or len(raw) != self._verified_blob_sizes[sha]:
                raise ValueError('cached immutable blob SHA mismatch')
            self._verified_blob_sizes.move_to_end(sha)
            if self._shared_verified_dir is not None:
                os.utime(self._shared_verified_dir / sha, None)
            return raw
        if sha not in self._verified_blobs:
            raw = self._read_blob_bytes(sha)
            if BLOB_DISK_THRESHOLD <= len(raw) <= BLOB_DISK_CAPACITY:
                try:
                    self._cache_large_blob(sha, raw)
                except OSError:
                    # A full/unavailable disk must not invalidate remote SHA
                    # verification or prevent the prior memory-only behavior.
                    pass
                else:
                    return raw
            if sum(map(len, self._verified_blobs.values())) + len(raw) > 128 * 1024 * 1024:
                self._verified_blobs.clear()
            self._verified_blobs[sha] = raw
        return self._verified_blobs[sha]

    def head(self):
        return self.requester('GET', '/git/ref/heads/' + quote(self.branch, safe=''))['object']['sha']

    def create_branch(self, branch, commit_sha):
        """Create an exact new ref, reconciling a service error before retry.

        This cannot move or overwrite an existing branch. A same-SHA existing
        ref is an acknowledged creation; a different SHA is a conflict.
        """
        suffix = '/git/ref/heads/' + quote(branch, safe='')
        def observed():
            try:
                actual = self.requester('GET', suffix)['object']['sha']
            except FileNotFoundError:
                return None
            if actual != commit_sha:
                raise StoreConflict('existing branch differs from requested seed')
            return actual
        actual = observed()
        if actual:
            return actual
        for attempt in range(3):
            try:
                value = self.requester('POST', '/git/refs',
                    {'ref': 'refs/heads/' + branch, 'sha': commit_sha})
                if value['object']['sha'] != commit_sha:
                    raise ValueError('created branch seed differs')
                return commit_sha
            except (GitHubRequestError, StoreConflict) as exc:
                if (isinstance(exc, GitHubRequestError)
                        and exc.details.get('category') != 'GITHUB_SERVICE_ERROR'):
                    raise
                self.retry_observations.append({'method': 'POST', 'endpoint': '/git/refs',
                    'attempt': attempt + 1, 'error_type': type(exc).__name__,
                    'details': exc.details if isinstance(exc, GitHubRequestError) else {'category': 'CONFLICT'}})
                # An uncertain POST is never blindly repeated. GET first;
                # unreadable ref state blocks instead of risking a duplicate.
                actual = observed()
                if actual:
                    return actual
                if isinstance(exc, StoreConflict) or attempt == 2:
                    raise
                time.sleep(attempt + 1)

    def _root(self, path, head):
        key = (path, head)
        if key in self._immutable_roots:
            raw, sha = self._immutable_roots[key]
            return (self._blob(sha) if raw is None else raw), sha
        value = self.requester('GET', '/contents/' + quote(path) + '?ref=' + head)
        raw = (base64.b64decode(value['content']) if value.get('encoding') == 'base64'
               else self._blob(value['sha']))
        if hashlib.sha1(f'blob {len(raw)}\0'.encode() + raw).hexdigest() != value['sha']:
            raise ValueError('GitHub content and SHA disagree')
        if len(self._immutable_roots) >= 16:
            self._immutable_roots.pop(next(iter(self._immutable_roots)))
        # Large roots already live in the bounded verified-blob cache; keeping
        # only their SHA here cannot pin another historical full document.
        self._immutable_roots[key] = (None if len(raw) > 1024 * 1024 else raw, value['sha'])
        return raw, value['sha']

    def read_at(self, path, commit_sha):
        """Read one immutable commit, avoiding transient mutable-ref lag."""
        if path not in ('future-candidates.json', 'future-tracking.json'):
            raise ValueError('unapproved sidecar path')
        if not commit_sha:
            raise ValueError('commit SHA required')
        raw, sha = self._root(path, commit_sha)
        document = json.loads(raw)
        if not isinstance(document, dict):
            raise ValueError('sidecar is not an object')
        if document.get('format') in (MANIFEST_FORMAT, ATOMIC_MANIFEST_FORMAT):
            stem = path[:-5]
            for index, part in enumerate(document['shards'], 1):
                expected = (f"{stem}.shards/by-sha256/{part['sha256']}.json"
                            if document['format'] == ATOMIC_MANIFEST_FORMAT else
                            f"{stem}.shards/{document['document_sha256']}/{stem}.part-{index:03d}.json")
                if part['path'] != expected:
                    raise ValueError('invalid shard path/order')
            document = assemble(document, lambda part: self._blob(part['git_sha']))
        return Snapshot(document, sha)

    def read(self, path):
        # A ref GET can briefly return the parent immediately after a
        # successful PATCH.  Keep this transport's verified publication as
        # the monotonic baseline; exact-commit reads are immutable.  A later
        # non-fast-forward PATCH still detects a real concurrent writer.
        return self.read_at(path, self.last_commit or self.head())

    def _create_verified_blob(self, raw):
        expected = hashlib.sha1(f'blob {len(raw)}\0'.encode() + raw).hexdigest()
        if expected in self._staged_blobs:
            return expected
        value = self._retry_object('POST', '/git/blobs',
                               {'encoding': 'base64', 'content': base64.b64encode(raw).decode()})
        if value['sha'] != expected:
            raise ValueError('created blob SHA mismatch')
        # A successful POST does not establish immediate GET visibility for an
        # unattached object. Link it to an immutable commit, then verify remote
        # bytes before exposing that commit through a branch ref.
        self._staged_blobs[expected] = raw
        return expected

    def write(self, path, document, expected_sha):
        return self.write_many({path:document},{path:expected_sha})[path]

    def _generation_entries(self,path,document,previous):
        if path not in ('future-candidates.json', 'future-tracking.json'):
            raise ValueError('unapproved sidecar path')
        raw = _raw(document)
        fields, chunks = _shards(document) if len(raw) * 4 // 3 > MAX_REQUEST_BYTES - 1024 else ([], [])
        entries = []
        if chunks:
            known = {p['sha256']: p for p in previous.get('shards', [])}
            parts = []
            document_digest = _sha(raw)
            for index, (data, count) in enumerate(chunks, 1):
                digest = _sha(data)
                # Keep the deployed v1 reader contract. New generation paths
                # reference unchanged immutable blobs without recreating them.
                name = f'{path[:-5]}.shards/{document_digest}/{path[:-5]}.part-{index:03d}.json'
                old = known.get(digest)
                if old:
                    sha = old['git_sha']
                    if self._blob(sha) != data:
                        raise ValueError('reused immutable blob differs')
                else:
                    sha = self._create_verified_blob(data)
                entries.append({'path': name, 'mode': '100644', 'type': 'blob', 'sha': sha})
                parts.append({'path': name, 'sha256': digest, 'git_sha': sha, 'item_count': count})
            counts = {f['name']: len(document[f['name']]) if f['kind'] != 'value' else 1 for f in fields}
            raw = _raw({'format': MANIFEST_FORMAT, 'document_sha256': document_digest,
                        'fields': fields, 'shards': parts, 'item_counts': counts,
                        'total_item_count': sum(counts.values())})
        root_sha = self._create_verified_blob(raw)
        entries.append({'path': path, 'mode': '100644', 'type': 'blob', 'sha': root_sha})
        # Publish the display projection in the same tree/ref as its source.
        # It omits archival repetition without mutating any authoritative data.
        source_digest = _sha(_raw(document))
        display = display_blob(path, document, source_digest)
        # Keep the exact gzip archive and every displayed field. When its
        # single base64 request would exceed the existing connection bound,
        # stage bounded content-addressed slices and a small gzip manifest.
        # The manifest and all slices share the same verified atomic commit.
        if len(display) > MAX_DISPLAY_ARCHIVE_BYTES:
            raise ValueError('display archive exceeds reader limit')
        if len(json.dumps({'encoding': 'base64', 'content': base64.b64encode(display).decode()}).encode()) > MAX_REQUEST_BYTES:
            limit = min(MAX_DISPLAY_PART_BYTES, (MAX_REQUEST_BYTES - 1024) * 3 // 4)
            if limit <= 0:
                raise ValueError('display part budget unavailable')
            display_parts = []
            staged_paths = set()
            for offset in range(0, len(display), limit):
                data = display[offset:offset + limit]
                digest = _sha(data)
                name = f'{path[:-5]}.ui.shards/by-sha256/{digest}.part'
                sha = self._create_verified_blob(data)
                if name not in staged_paths:
                    entries.append({'path':name, 'mode':'100644', 'type':'blob', 'sha':sha})
                    staged_paths.add(name)
                display_parts.append({'path':name, 'sha256':digest, 'size':len(data)})
            display = gzip.compress(_raw({'format':'bct-sidecar-display-shards-v1',
                     'source_document_sha256':source_digest, 'archive_sha256':_sha(display),
                     'archive_size':len(display), 'parts':display_parts}), mtime=0)
        display_sha = self._create_verified_blob(display)
        display_path=path[:-5]+'.ui.json.gz'
        entries.append({'path':display_path,'mode':'100644','type':'blob','sha':display_sha})
        return entries,root_sha,display_sha

    def write_many(self,documents,expected_shas):
        """Publish tracking, queue and UI as one verified generation/ref move."""
        if (not documents or set(documents)!=set(expected_shas)
                or set(documents)-{'future-candidates.json','future-tracking.json'}):
            raise ValueError('unapproved sidecar generation paths')
        self._staged_blobs = {}
        head=self.last_commit or self.head();previous={};roots={};changed=[]
        # Check every source SHA before making any blobs. A stale tracking
        # base must not publish an independently fresh candidate projection.
        for path,document in documents.items():
            prior_raw,actual_sha=self._root(path,head)
            if actual_sha!=expected_shas[path]:raise StoreConflict('sidecar SHA changed')
            prior=json.loads(prior_raw);previous[path]=prior;roots[path]=actual_sha
            raw=_raw(document)
            unchanged=(prior_raw==raw or (prior.get('format') in (MANIFEST_FORMAT,ATOMIC_MANIFEST_FORMAT)
                       and prior['document_sha256']==_sha(raw)))
            if not unchanged:changed.append(path)
        if not changed:return roots
        commit=self.requester('GET','/git/commits/'+head)
        entries=[];displays={}
        for path in changed:
            generation,root_sha,display_sha=self._generation_entries(path,documents[path],previous[path])
            entries.extend(generation);roots[path]=root_sha;displays[path[:-5]+'.ui.json.gz']=display_sha
        tree = self._retry_object('POST', '/git/trees',
                                  {'base_tree': commit['tree']['sha'], 'tree': entries})
        try:
            saved = self.requester('POST', '/git/commits', {'message': 'Persist verified BCT sidecar generation',
                                  'tree': tree['sha'], 'parents': [head]})
        except GitHubRequestError as exc:
            if exc.details.get('status') != 422:
                raise
            def object_sha(value):
                return value if (isinstance(value, str) and len(value) == 40
                                 and all(c in '0123456789abcdef' for c in value)) else None
            # No retry or ref mutation on an unexplained validation rejection.
            # Preserve only safe immutable object IDs and counts for read-only diagnosis.
            raise GitHubRequestError({**exc.details,
                'staged_commit_parent': object_sha(head),
                'staged_commit_tree': object_sha(tree.get('sha')),
                'staged_commit_entry_count': len(entries)}) from None
        for sha, expected in self._staged_blobs.items():
            if self._blob(sha) != expected:
                raise ValueError('linked blob readback mismatch')
        linked = self.requester('GET', '/git/trees/' + tree['sha'] + '?recursive=1')
        if linked.get('truncated'):
            raise ValueError('complete linked tree required before publication')
        paths = {entry['path']: entry['sha'] for entry in linked['tree']
                 if entry['type'] == 'blob'}
        for entry in entries:
            if paths.get(entry['path']) != entry['sha']:
                raise ValueError('linked commit path readback mismatch')
        self._staged_blobs.clear()
        try:
            # The non-forced ref update is the CAS: a sibling commit produced
            # by another writer is rejected by GitHub.  A pre-PATCH ref GET is
            # intentionally avoided because mutable-ref visibility can lag
            # behind the already verified parent commit.
            result = self.requester('PATCH', '/git/refs/heads/' + quote(self.branch, safe=''),
                                    {'sha': saved['sha'], 'force': False})
        except StoreConflict:
            # Let store_patch's one preserving rebase read the remote writer,
            # rather than pinning this transport to our former baseline.
            self.last_commit = None
            raise
        if result['object']['sha'] != saved['sha']:
            raise ValueError('published ref does not match created commit')
        self.last_commit = saved['sha']
        # Read the exact published commit, independent of mutable ref visibility.
        for path,root_sha in roots.items():
            if self._root(path,saved['sha'])[1]!=root_sha:
                raise ValueError('published root readback mismatch')
        for path,display_sha in displays.items():
            if self._root(path,saved['sha'])[1]!=display_sha:
                raise ValueError('published display readback mismatch')
        return roots


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--repository', default=os.environ.get('GITHUB_REPOSITORY'))
    parser.add_argument('--branch', default='future-bottleneck-data')
    parser.add_argument('--path', choices=['future-candidates.json', 'future-tracking.json'], required=True)
    parser.add_argument('--change', type=Path, required=True)
    parser.add_argument('--candidates', type=Path)
    parser.add_argument('--pending', type=Path, required=True)
    parser.add_argument('--verified-cache-dir', type=Path)
    args = parser.parse_args()
    change = json.loads(args.change.read_text())
    cache_options = {'verified_cache_dir': args.verified_cache_dir} if args.verified_cache_dir else {}
    transport = GitHubTransport(args.repository, args.branch, os.environ.get('GITHUB_TOKEN'), **cache_options)
    reference = json.loads(args.candidates.read_text()) if args.candidates else None
    result = store_patch(transport, args.path, owner=change['owner'], patch=change['patch'],
                         operation_id=change['operation_id'],
                         version_refs=change.get('version_refs', []), reference_document=reference,
                         prepared_document=change.get('prepared_document'))
    print(json.dumps({'status': result.status, 'reason': result.reason, 'sha': result.sha}))
    if result.status not in ('APPLIED', 'ALREADY_APPLIED'):
        args.pending.parent.mkdir(parents=True, exist_ok=True)
        args.pending.write_text(json.dumps(change, ensure_ascii=False, indent=2) + '\n')
        raise SystemExit(1)


if __name__ == '__main__':
    main()
