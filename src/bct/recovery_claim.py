"""Reconcile an uncertain exact-version claim only after its owner stopped.

The stopped-owner observer is external to the stored record. A missing or
invalid result keeps PROCESSING; neither an age nor a timeout unlocks it.
"""
from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json

from .future_reader import validate_output
from .future_local_reader import LocalCPUQuickReader
from .future_review import READER_VERSION, event_groups, save_review
from .future_worker import _key, _patch, _runs, _run_patch, LOCK_ID
from .future_store import apply_owned_patch


def reconcile_returned(transport, candidates_path, tracking_path, *, payload,
                       response, native_receipt, setup_receipt, stopped_owner):
    c = transport.read(candidates_path).document
    t = transport.read(tracking_path).document
    work_id = 'quick-version-' + _key(payload['document_id'], payload['body_sha256'], READER_VERSION)
    current = _runs(t).get(work_id, {})
    proof = stopped_owner(current.get('run_id'))
    if (current.get('state') != 'RUNNING' or proof.get('stopped') is not True
            or proof.get('owner') != current.get('run_id')
            or proof.get('observed_process_exit_code') != 130
            or not proof.get('execution_id') or not proof.get('observed_at')):
        raise ValueError('uncertain claim owner was not independently observed stopped')
    if (current.get('document_id') != payload['document_id']
            or current.get('body_sha256') != payload['body_sha256']
            or current.get('read_start') != payload['read_start']
            or hashlib.sha256(payload['body'].encode()).hexdigest() != payload['body_sha256']
            or len(payload['body']) != payload['expected_read_end']):
        raise ValueError('uncertain claim source or range differs')
    decision = validate_output(response['review'], payload)
    # Validate the preserved native receipt independently of the worker response.
    tokens = native_receipt.get('prompt_tokens')
    output = native_receipt.get('timings', {}).get('predicted_n')
    if (LocalCPUQuickReader(setup_receipt).preflight() is not None
            or native_receipt.get('model') != setup_receipt['alias']
            or response.get('model') != setup_receipt['model']
            or response.get('model_revision') != setup_receipt['revision']
            or response.get('inference_receipt', {}).get('llama_cpp_sha') != setup_receipt['llama_cpp_sha']
            or response.get('provider') != 'local-cpu' or response.get('api_cost_usd') != 0
            or response.get('usage') != {'input_tokens': tokens, 'output_tokens': output}
            or type(tokens) is not int or tokens <= 0 or type(output) is not int or output <= 0
            or native_receipt.get('tokens_evaluated') != tokens
            or native_receipt.get('truncated') is not False
            or native_receipt.get('stop_type') not in ('eos', 'word')
            or native_receipt.get('document_id') != payload['document_id']
            or native_receipt.get('body_sha256') != payload['body_sha256']
            or native_receipt.get('expected_read_end') != payload['expected_read_end']
            or validate_output(json.loads(native_receipt['content']), payload) != decision
            or decision['disposition'] == 'INCOMPLETE'):
        raise ValueError('stopped owner native result is not a complete validated reading')
    ref = (payload['document_id'], payload['body_sha256'])
    event = next(key for key, value in event_groups(c).items()
                 if {'document_id': ref[0], 'body_sha256': ref[1]} in value['documents'])
    review_id = 'auto-quick-' + _key(*ref, READER_VERSION, payload['read_start'])
    now = datetime.now(timezone.utc).isoformat()
    result_hash = hashlib.sha256(json.dumps(response, sort_keys=True).encode()).hexdigest()
    review = {**decision, 'review_id': review_id, 'document_id': ref[0],
        'body_sha256': ref[1], 'reader_version': READER_VERSION, 'kind': 'quick',
        'read_start': payload['read_start'], 'reviewed_at': now, 'worker_event_id': event,
        'worker_provider': 'local-cpu', 'worker_model': response['model'],
        'reconciled_stopped_owner': proof['owner'], 'preserved_result_sha256': result_hash}
    saved = save_review(transport, tracking_path, c, review)
    if saved.status not in ('APPLIED', 'ALREADY_APPLIED'):
        raise RuntimeError('stopped owner review was not saved')
    latest = transport.read(tracking_path).document
    if _runs(latest).get(work_id) != current:
        raise RuntimeError('uncertain claim changed during result reconciliation')
    event_id = 'claim-reconciliation-' + _key(work_id, proof['owner'], result_hash)
    completed = {**current, 'state': 'SUCCESS', 'review_id': review_id,
                 'reconciled_at': now, 'reconciliation_id': event_id}
    # The previous RUNNING bytes remain as a linked, immutable event.
    event_record = {'type': 'stopped_owner_result_reconciliation', 'state': 'PASS',
        'previous_claim': deepcopy(current), 'stopped_owner_proof': deepcopy(proof),
        'preserved_result_sha256': result_hash, 'review_id': review_id, 'reconciled_at': now}
    confirmed = _patch(transport, tracking_path,
        {'runs': {work_id: completed, event_id: event_record}}, event_id, latest)
    if confirmed['reviews'][review_id]['preserved_result_sha256'] != result_hash:
        raise RuntimeError('stopped owner review readback differs')
    return {'work_id': work_id, 'review_id': review_id, 'reconciliation_id': event_id,
            'preserved_result_sha256': result_hash, 'previous_claim': current}



# Reviewed incident: GitHub run and job are terminal, but its reader step
# retains a stale in_progress marker. Do not generalize this exception to
# other worker owners, jobs, attempts or version sets.
_STALE_STEP_OWNER = 'quick-worker-60a5b16c16ab4c048b68209e72542e86'
_STALE_STEP_CLAIMED = '2026-12-24T07:09:16.165278+00:00'
_STALE_STEP_HOST = {'run_id': 51523118039, 'run_attempt': 1,
                    'code_sha': '811ba71d7d0cddf626983cf853d6290f9ff7eabc'}
_STALE_STEP_JOB = 159231380814
_STALE_STEP_VERSIONS = frozenset('quick-version-' + v for v in (
    'aea0235fbdacb1b2a13084b269c0396f', '80acf5cac46d5de76765815b814840a8',
    '0e06d1a8fd2cb1fd9c3f54ee852fa309', 'ca8191d888a8258c801252b523c15a88',
    '9286db14244daeae6893aad0b71fa866'))


def _reviewed_stale_reader_stop(transport, lock, binding, job, step):
    if (lock.get('owner') != _STALE_STEP_OWNER
            or lock.get('claimed_at') != _STALE_STEP_CLAIMED
            or binding != _STALE_STEP_HOST or job.get('id') != _STALE_STEP_JOB
            or job.get('conclusion') != 'failure'
            or job.get('started_at') != '2026-12-24T06:04:13Z'
            or job.get('completed_at') != '2026-12-24T08:05:21Z'
            or step.get('number') != 11 or step.get('status') != 'in_progress'
            or step.get('conclusion') is not None or step.get('completed_at') is not None
            or step.get('started_at') != '2026-12-24T07:03:27Z'):
        raise ValueError('hosted reader step not independently confirmed stopped')
    later = [s for s in job['steps'] if s.get('number', 0) > 11]
    earlier = [s for s in job['steps'] if s.get('number') == 10]
    if (len(earlier) != 1 or earlier[0].get('name') != 'Publish candidate sidecar only'
            or earlier[0].get('status') != 'completed' or earlier[0].get('conclusion') != 'success'
            or earlier[0].get('completed_at') != step['started_at']
            or {s['number'] for s in later} != {12, 13, 14, 27, 28} or len(later) != 5
            or any(s.get('status') != 'pending' or s.get('conclusion') is not None
                   or s.get('started_at') is not None or s.get('completed_at') is not None for s in later)):
        raise ValueError('reviewed stale reader job sequence changed')
    # Independently retrieve the exact terminal job, not just the attempt list.
    direct = transport.requester('GET', '/actions/jobs/' + str(_STALE_STEP_JOB))
    keys = ('id', 'name', 'run_id', 'run_attempt', 'head_sha', 'status', 'conclusion',
            'started_at', 'completed_at', 'steps')
    if not isinstance(direct, dict) or any(direct.get(k) != job.get(k) for k in keys):
        raise ValueError('terminal job endpoints disagree')
    return job['completed_at']


def recover_stopped_worker_lock(transport, tracking_path, *, legacy=None):
    """Recover only the global lock after an independently stopped hosted job.

    A successful per-version save may be partial; it is not promoted here.
    The existing review, progress, version and failure records remain intact.
    Uncertain in-flight versions, missing receipts, and concurrent changes
    fail closed. No model calls or source fetches are made by this recovery.
    """
    snapshot = transport.read(tracking_path)
    tracking = snapshot.document
    runs = _runs(tracking)
    lock = runs.get(LOCK_ID, {})
    if lock.get('state') != 'RUNNING':
        return None
    owner = lock.get('owner')
    if not isinstance(owner, str) or not owner.startswith('quick-worker-'):
        raise ValueError('unknown global worker owner')
    binding = lock.get('hosting_execution')
    pinned = binding is None
    if pinned:
        if (not legacy or legacy.get('owner') != owner
                or legacy.get('claimed_at') != lock.get('claimed_at')):
            raise ValueError('unbound legacy claim must have exact reviewed proof')
        binding = legacy.get('hosting_execution')
    if (not isinstance(binding, dict)
            or type(binding.get('run_id')) is not int or binding['run_id'] <= 0
            or type(binding.get('run_attempt')) is not int or binding['run_attempt'] <= 0
            or not isinstance(binding.get('code_sha'), str)
            or len(binding['code_sha']) != 40):
        raise ValueError('invalid hosted claim binding')
    rid, attempt, code_sha = (binding[k] for k in ('run_id', 'run_attempt', 'code_sha'))
    run = transport.requester('GET', '/actions/runs/' + str(rid))
    if (run.get('id') != rid or run.get('run_attempt') != attempt
            or run.get('head_sha') != code_sha or run.get('head_branch') != 'main'
            or run.get('path') != '.github/workflows/future-bottleneck.yml'
            or run.get('status') != 'completed'
            or run.get('conclusion') not in ('failure', 'cancelled', 'timed_out')):
        raise ValueError('hosted worker run not independently confirmed stopped')
    listing = transport.requester('GET', f'/actions/runs/{rid}/attempts/{attempt}/jobs?per_page=100')
    jobs = listing['jobs']
    matches = [j for j in jobs if j.get('name') == 'candidates']
    if listing.get('total_count') != len(jobs) or len(matches) != 1:
        raise ValueError('hosted worker job not uniquely identified')
    job = matches[0]
    if (job.get('run_id') != rid or job.get('run_attempt') != attempt
            or job.get('head_sha') != code_sha or job.get('status') != 'completed'
            or job.get('conclusion') not in ('failure', 'cancelled', 'timed_out')
            or not isinstance(job.get('id'), int)
            or (pinned and job['id'] != legacy.get('job_id'))):
        raise ValueError('hosted worker job not independently confirmed stopped')
    steps = [s for s in job.get('steps', [])
             if s.get('name') == 'Read FULL sources with pinned cost-zero CPU reader']
    if len(steps) != 1:
        raise ValueError('hosted reader step not independently confirmed stopped')
    stale_step = (steps[0].get('status') != 'completed'
                  or steps[0].get('conclusion') not in ('failure', 'cancelled', 'timed_out'))
    if stale_step:
        # This is a conservative upper bound from the terminated hosted job;
        # it is deliberately NOT recorded as the step's completion time.
        reader_end = _reviewed_stale_reader_stop(transport, lock, binding, job, steps[0])
    else:
        reader_end = steps[0].get('completed_at')

    def stamp(value):
        try:
            parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
            if parsed.tzinfo is not None:
                return parsed
        except (AttributeError, TypeError, ValueError):
            pass
        raise ValueError('invalid hosted reader timestamp')

    step_start, step_end = stamp(steps[0].get('started_at')), stamp(reader_end)
    claimed_at = stamp(lock.get('claimed_at'))
    if not step_start <= claimed_at <= step_end <= stamp(job.get('completed_at')):
        raise ValueError('global claim does not belong to the stopped reader interval')
    versions = {key: value for key, value in runs.items() if value.get('run_id') == owner}
    if (not versions or (pinned and sorted(versions) != sorted(legacy.get('version_ids', [])))
            or (stale_step and set(versions) != _STALE_STEP_VERSIONS)):
        raise ValueError('stopped worker exact version records missing or different')
    for key, version in versions.items():
        if (not key.startswith('quick-version-') or version.get('state') != 'SUCCESS'
                or not claimed_at <= stamp(version.get('finished_at')) <= step_end):
            raise ValueError('uncertain exact version claim remains held')
        review = tracking.get('reviews', {}).get(version.get('review_id'))
        if (not isinstance(review, dict) or review.get('kind') != 'quick'
                or review.get('worker_provider') != 'local-cpu'
                or (stale_step and (review.get('read_complete') is not True
                                    or version.get('estimated_cost_usd') != 0))
                or any(review.get(k) != version.get(k) for k in
                       ('review_id', 'document_id', 'body_sha256', 'read_start'))):
            raise ValueError('saved exact version review missing or different')
    # No inference of a completed batch: only release the orphaned mutex.
    # A single CAS of the entire current tracking document makes any concurrent
    # state change a hard conflict; never rebase a proof of an older lock.
    recovery_id = 'global-claim-recovery-' + _key(owner, rid, attempt, job['id'])
    now = datetime.now(timezone.utc).isoformat()
    event = {'type': 'stopped_host_global_claim_recovery', 'state': 'PASS',
             'previous_claim': deepcopy(lock), 'hosting_execution': deepcopy(binding),
             'host_job_id': job['id'], 'host_job_conclusion': job['conclusion'],
             'host_reader_step': deepcopy(steps[0]), 'saved_versions': sorted(versions),
             'reconciled_at': now, 'batch_completion_claimed': False}
    if stale_step:
        event['host_reader_stop_proof'] = 'EXACT_TERMINAL_JOB_STALE_STEP'
        event['host_job_completed_at'] = reader_end
    patch = _run_patch({'runs': {LOCK_ID: {'state': 'IDLE', 'owner': owner,
                      'released_at': now, 'recovery_id': recovery_id},
                      recovery_id: event}}, tracking)
    updated = apply_owned_patch(tracking, owner='review', patch=patch,
                                operation_id=recovery_id, prepared_document=tracking)
    transport.write(tracking_path, updated, snapshot.sha)
    confirmed = transport.read(tracking_path).document
    if confirmed != updated:
        raise RuntimeError('global claim recovery readback differs')
    return {'recovery_id': recovery_id, 'host_job_id': job['id'],
            'saved_version_count': len(versions)}
