"""Gate 0 then Gate 1 on a real runner; no source/review/forecast promotions."""
import hashlib
import json
import os
import re
from pathlib import Path
import sqlite3
import subprocess
import sys
import traceback
import time
from typing import Any
from datetime import datetime, timezone

from bct.future_github import GitHubTransport, GitHubRequestError, _raw
from bct.future_review import queue_summary
from bct.future_store import store_patch, StoreConflict
from bct.future_worker import _runs, _run_patch
from bct.recovery_preservation import (verify as verify_preservation, seal,
                                       restore_version_records)
from bct.recovery_storage_probe import read_generation_at, verify_atomic_recovery


def command(*args):
    return subprocess.check_output(args, text=True).strip()


def restore_generation(transport, original, tracking, recovered_baseline, trusted, baselines):
    """Rebase a sealed-record restoration without losing a normal writer."""
    conflicts: list[dict[str, Any]] = []
    for attempt in range(3):
        repaired, receipts = restore_version_records(original.document, recovered_baseline, trusted)
        for baseline in (*baselines, recovered_baseline):
            verify_preservation(repaired, tracking.document, baseline)
        if not receipts:
            return original, tracking, {'status': 'PASS', 'restored_version_records': [],
                                        'concurrent_conflicts': conflicts, 'tracking_unchanged': True}
        try:
            roots = transport.write_many(
                {'future-candidates.json': repaired, 'future-tracking.json': tracking.document},
                {'future-candidates.json': original.sha, 'future-tracking.json': tracking.sha})
        except (StoreConflict, ValueError) as exc:
            if not isinstance(exc, StoreConflict) and str(exc) != 'sidecar SHA changed':
                raise
            if attempt == 2:
                raise
            conflicts.append({'attempt': attempt + 1, 'reason': str(exc)})
            head = transport.head()
            original = transport.read_at('future-candidates.json', head)
            tracking = transport.read_at('future-tracking.json', head)
            transport.last_commit = head
            continue
        saved = transport.last_commit
        candidate = transport.read_at('future-candidates.json', saved)
        confirmed_tracking = transport.read_at('future-tracking.json', saved)
        if candidate.document != repaired or confirmed_tracking.document != tracking.document:
            raise ValueError('immutable preservation repair readback differs')
        for baseline in (*baselines, recovered_baseline):
            verify_preservation(candidate.document, confirmed_tracking.document, baseline)
        return candidate, confirmed_tracking, {'status': 'PASS', 'published_commit': saved,
            'root_shas': roots, 'restored_version_records': receipts,
            'concurrent_conflicts': conflicts, 'tracking_unchanged': True}
    raise StoreConflict('restoration publication could not acquire a stable generation')


def require_projection_head(transport, pinned_head):
    """Check that one immutable two-root projection is still current.

    This is an early stale-input detector, not the atomicity guarantee.
    GitHubTransport's non-forced ref update remains the final CAS.
    """
    observed = transport.head()
    if observed != pinned_head:
        raise StoreConflict('sidecar SHA changed')
    return observed


def capture_baseline_heads(requester, report, code_sha):
    """Verify immutable commits remotely; fetch only the SQLite input locally.

    The other three branches are used as identity/lineage pointers, never as
    local file inputs. Their API commit objects are bound to the ls-remote SHA;
    actual sidecar blobs remain fully verified by read_at below.
    """
    refs = {}
    for branch in ('main', 'data', 'future-bottleneck-data', 'ops/recovery-20261010'):
        ref = 'refs/heads/' + branch
        line = command('git', 'ls-remote', 'origin', ref).split()
        if len(line) != 2 or line[1] != ref or not re.fullmatch(r'[0-9a-f]{40}', line[0]):
            raise ValueError('required immutable snapshot ref missing or malformed: ' + branch)
        sha = line[0]
        if branch == 'main' and sha != code_sha:
            raise ValueError('immutable snapshot code differs from running Gate')
        commit = requester('GET', '/git/commits/' + sha)
        tree = (commit.get('tree') or {}).get('sha')
        if commit.get('sha') != sha or not isinstance(tree, str) or not re.fullmatch(r'[0-9a-f]{40}', tree):
            raise ValueError('immutable snapshot commit or tree mismatch: ' + branch)
        refs[branch] = sha
        report.setdefault('snapshot_commit_proofs', []).append({
            'branch': branch, 'sha': sha, 'tree_sha': tree
        })
    started = time.monotonic()
    subprocess.run(['git', 'fetch', '--no-tags', '--depth=1', 'origin', refs['data']],
                   check=True, timeout=600)
    report['snapshot_fetches'] = [{
        'branch': 'data', 'sha': refs['data'],
        'seconds': round(time.monotonic() - started, 3), 'depth': 1
    }]
    print(json.dumps({'snapshot_fetch': report['snapshot_fetches'][-1]}), flush=True)
    return refs


def main():
    root = Path(os.environ['RUNNER_TEMP']) / 'bct-recovery'
    root.mkdir(exist_ok=True)
    report: dict[str, Any] = {'version': 1, 'status': 'BLOCKED', 'stage': 0,
              'run_id': os.environ['GITHUB_RUN_ID'],
              'code_sha': os.environ['GITHUB_SHA'], 'started_at': datetime.now(timezone.utc).isoformat(),
              'prediction_performance': 'UNVERIFIED', 'live_early': 0}
    try:
        transport = GitHubTransport(os.environ['GITHUB_REPOSITORY'], 'future-bottleneck-data',
                                    os.environ['GITHUB_TOKEN'])
        refs = capture_baseline_heads(transport.requester, report, report['code_sha'])
        report['baseline_heads'] = refs
        database = root / 'canonical.sqlite3'
        subprocess.run([sys.executable, '.github/scripts/rss_state.py',
                        'load-ref', refs['data'], str(database)], check=True)
        con = sqlite3.connect('file:' + str(database) + '?mode=ro', uri=True)
        if con.execute('pragma integrity_check').fetchall() != [('ok',)]:
            raise RuntimeError('canonical database integrity failure')
        con.close()
        report['database_sha256'] = hashlib.sha256(database.read_bytes()).hexdigest()
        initial_head = transport.head()
        original = transport.read_at('future-candidates.json', initial_head)
        tracking = transport.read_at('future-tracking.json', initial_head)
        preservation_baseline=json.loads(Path('config/bct-recovery-preservation.json').read_text())
        report['identity_preservation']=verify_preservation(original.document,tracking.document,preservation_baseline)
        request=json.loads(Path('.github/bct-recovery-request.json').read_text())
        retained_path=Path('config/bct-recovery-retained-seal.json')
        retained_baseline=None
        if request.get('retained_seal_sha256'):
            if hashlib.sha256(retained_path.read_bytes()).hexdigest()!=request['retained_seal_sha256']:
                raise ValueError('retained production preservation seal differs')
            retained_baseline=json.loads(retained_path.read_text())
        recovered_seal=Path(os.environ['RUNNER_TEMP'])/'bct-recovery-resume/recovery-preservation-seal.json'
        if recovered_seal.exists():
            request=json.loads(Path('.github/bct-recovery-request.json').read_text())
            expected=request.get('resume_file_sha256',{}).get('recovery-preservation-seal.json')
            if hashlib.sha256(recovered_seal.read_bytes()).hexdigest()!=expected:
                raise ValueError('recovered preservation seal must be pinned in resume request')
            recovered_baseline=json.loads(recovered_seal.read_text())
            try:
                report['recovered_identity_preservation']=verify_preservation(
                    original.document,tracking.document,recovered_baseline)
            except ValueError as exc:
                if str(exc) != 'preserved source version judgment changed':
                    raise
                checkpoint_path=Path(os.environ['RUNNER_TEMP'])/'bct-recovery-resume/checkpoint.json'
                checkpoint=json.loads(checkpoint_path.read_text())
                trusted_commit=checkpoint.get('queue_recovery_commit')
                if not isinstance(trusted_commit,str) or len(trusted_commit)!=40:
                    raise ValueError('sealed trusted generation commit missing') from exc
                trusted=transport.read_at('future-candidates.json',trusted_commit)
                transport.last_commit = initial_head
                baselines = [preservation_baseline]
                if retained_baseline is not None:
                    baselines.append(retained_baseline)
                confirmed_candidate, confirmed_tracking, restoration = restore_generation(
                    transport, original, tracking, recovered_baseline, trusted.document, baselines)
                report['recovered_identity_preservation']=verify_preservation(
                    confirmed_candidate.document,confirmed_tracking.document,recovered_baseline)
                report['preservation_repair']={**restoration, 'trusted_commit':trusted_commit}
                original,tracking=confirmed_candidate,confirmed_tracking
        if retained_baseline is not None:
            report['retained_identity_preservation']=verify_preservation(
                original.document,tracking.document,retained_baseline)
        # A later failed gate must still carry the verified current baseline.
        (root/'recovery-preservation-seal.json').write_text(
            json.dumps(seal(original.document,tracking.document),ensure_ascii=False,indent=2)+'\n')
        before = queue_summary(original.document, tracking.document)
        # The immutable repair baseline includes these records, regardless of
        # subsequent legitimate inflow/recovery. Never initialize over them.
        if before['completed_documents'] < 184 or before['preserved_versions'] < 4023:
            raise RuntimeError('baseline records missing')
        failures = [r for r in _runs(tracking.document).values()
                    if isinstance(r, dict) and r.get('type') == 'queue_resolution' and r.get('state') == 'FAIL']
        identities = {(r['document_id'], r.get('body_sha256') or r.get('source_version')) for r in failures}
        if len(identities) < 3696:
            raise RuntimeError('failure history missing')
        (root / 'baseline-candidates.json').write_bytes(_raw(original.document))
        (root / 'baseline-tracking.json').write_bytes(_raw(tracking.document))
        report.update(stage=1, gate0='PASS', baseline_queue=before,
                      tracked_failed_versions=len(identities))
        # A separate branch tests real token permissions and both sidecar paths.
        probe_branch = 'ops/bct-storage-probe-' + os.environ['GITHUB_RUN_ID']
        transport.create_branch(probe_branch, refs['future-bottleneck-data'])
        probe = GitHubTransport(os.environ['GITHUB_REPOSITORY'], probe_branch, os.environ['GITHUB_TOKEN'])
        candidate_test = store_patch(probe, 'future-candidates.json', owner='collection',
            patch={'summary': {'storage_probe_run': report['run_id']}}, operation_id='probe-' + report['run_id'])
        if candidate_test.status != 'APPLIED':
            raise RuntimeError('candidate probe pending: ' + str(candidate_test.reason))
        probe_tracking = probe.read('future-tracking.json').document
        review_test = store_patch(probe, 'future-tracking.json', owner='review',
            patch=_run_patch({'runs': {'storage-probe-' + report['run_id']: {'type': 'storage_probe', 'state': 'PASS',
                     'actual_execution': True, 'run_id': report['run_id']}}}, probe_tracking),
            prepared_document=probe_tracking, operation_id='probe-review-' + report['run_id'])
        if review_test.status != 'APPLIED':
            raise RuntimeError('tracking probe pending: ' + str(review_test.reason))
        if probe.read('future-candidates.json').document['summary']['storage_probe_run'] != report['run_id']:
            raise RuntimeError('probe readback failed')
        report['probe_branch'] = probe_branch
        report['atomic_recovery_probe'] = verify_atomic_recovery(probe, report['run_id'])
        report['probe_commit'] = probe.head()
        # Keep both roots on the already verified immutable generation. GitHub
        # may briefly return the pre-repair document through the mutable ref;
        # the final CAS safely rejects a real concurrent writer instead of
        # composing a queue projection from that stale view.
        # The independent fault probe can take minutes; normal collection and
        # reading may legitimately advance production in that window. Project
        # from the latest immutable pair, never from the pre-probe generation.
        # The final non-forced CAS still rejects a later concurrent writer.
        report['baseline_queue_before_probe'] = before
        for attempt in range(5):
            production_base = transport.head()
            report['projection_generation'] = production_base
            generation = read_generation_at(transport, production_base)
            original = generation['future-candidates.json']
            tracking = generation['future-tracking.json']
            transport.last_commit = production_base  # verified pair is the CAS parent
            verify_preservation(original.document, tracking.document, preservation_baseline)
            if retained_baseline is not None:
                verify_preservation(original.document, tracking.document, retained_baseline)
            if recovered_seal.exists():
                verify_preservation(original.document, tracking.document, recovered_baseline)
            before = queue_summary(original.document, tracking.document)
            report['baseline_queue'] = before
            (root/'recovery-preservation-seal.json').write_text(
                json.dumps(seal(original.document, tracking.document), ensure_ascii=False, indent=2)+'\n')
            candidates_path, tracking_path = root / 'future-candidates.json', root / 'future-tracking.json'
            candidates_path.write_bytes(_raw(original.document));tracking_path.write_bytes(_raw(tracking.document))
            subprocess.run(['python', '.github/scripts/future_queue_snapshot.py', '--candidates', str(candidates_path),
                            '--tracking', str(tracking_path), '--output-dir', str(root)], check=True,
                           stdout=(root / 'queue-projection.log').open('w'))
            final = json.loads(candidates_path.read_text())
            # The local script composes owned bundle/queue patches. Publish their
            # combined final state once, so no intermediate projection is visible.
            if set(final['results']) != set(original.document['results']):
                raise RuntimeError('candidate set changed during storage repair')
            if final['results'] != original.document['results']:
                raise RuntimeError('source records changed during storage repair')
            # The snapshot was read from a single immutable commit. Its
            # projection may take time while another writer advances the ref.
            # Recheck just before publication; the non-forced Git CAS inside
            # transport.write also protects a later race.
            phase = 'PREWRITE'
            try:
                require_projection_head(transport, production_base)
                phase = 'ATOMIC_CAS'
                transport.write('future-candidates.json', final, original.sha)
            except StoreConflict as exc:
                latest_head = transport.head()
                report.setdefault('projection_conflicts', []).append({
                    'attempt': attempt + 1,
                    'phase': phase,
                    'pinned_generation': production_base,
                    'observed_generation': latest_head,
                    'generation_advanced': latest_head != production_base,
                    'reason': str(exc),
                })
                # Nothing from a stale projection is force-pushed or marked
                # published. Read both authoritative roots again at the next
                # identical immutable generation; after bounded contention,
                # fail closed and leave all prior data intact.
                transport.last_commit = None
                if attempt == 4:
                    raise
                time.sleep(min(2 ** attempt, 4))
                continue
            break
        # GitHub may briefly serve the old mutable ref after a successful
        # fast-forward. Verify the immutable commit returned by the atomic
        # publisher; write_many already verified the ref-update response.
        confirmed = transport.read_at('future-candidates.json', transport.last_commit)
        if confirmed.document != final:
            raise RuntimeError('production generation readback differs')
        if transport.read_at('future-tracking.json', transport.last_commit).document != tracking.document:
            raise RuntimeError('tracking changed during storage repair')
        after = queue_summary(confirmed.document, tracking.document)
        for key in ('completed_documents', 'failed_versions', 'failure_reasons', 'preserved_versions'):
            if before[key] != after[key]:
                raise RuntimeError('storage repair changed queue baseline: ' + key)
        report.update(status='PASS', gate1='PASS', publication_commit=transport.last_commit,
                      candidate_blob_sha=confirmed.sha, after_queue=after,
                      candidate_sha256=hashlib.sha256(_raw(final)).hexdigest(),
                      prior_403_cause='UNCLASSIFIED_OLD_RESPONSE_NOT_RETAINED',
                      classification_tests='PRIMARY/SECONDARY_RATE_LIMIT, ACCESS_DENIED, absent header covered',
                      next_stage=2, resume_condition='Gate 2 requires real source acquisition; candidate schedule remains paused')
    except Exception as exc:
        report.update(error_type=type(exc).__name__, error=str(exc),
                      resume_condition='Fix or change the recorded blocker; rerun from Gate 0, never unchanged retries')
        if isinstance(exc, GitHubRequestError):
            report['github_response'] = exc.details
        # Local trace identifies code lines and excludes request headers/body.
        (root / 'failure-trace.log').write_text(traceback.format_exc())
    finally:
        report['finished_at'] = datetime.now(timezone.utc).isoformat()
        (root / 'checkpoint.json').write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n')
        print(json.dumps({k: report.get(k) for k in ('status', 'stage', 'gate0', 'gate1', 'error', 'publication_commit')}))
    return 0 if report['status'] == 'PASS' else 1


if __name__ == '__main__':
    raise SystemExit(main())
