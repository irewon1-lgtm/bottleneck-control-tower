"""Reconcile an uncertain exact-version claim only after its owner stopped.

The stopped-owner observer is external to the stored record. A missing or
invalid result keeps PROCESSING; neither an age nor a timeout unlocks it.
"""
from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json
import re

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


# Independently verified second incident: ten saved version records, of
# which two are explicitly incomplete. This is a mutex recovery, not
# approval or completion of those source versions.
_PARTIAL_STALE_INCIDENT = {'owner': 'quick-worker-3b275d7479a545a09a4e7b217863eb50',
 'claimed_at': '2026-12-24T15:20:41.431575+00:00',
 'host': {'run_id': 51601210939, 'run_attempt': 1, 'code_sha': 'e5551802df50556c261dfb26148f51a86548ace9'},
 'job': 159490387224,
 'job_started': '2026-12-24T14:08:01Z',
 'job_completed': '2026-12-24T16:32:10Z',
 'reader_started': '2026-12-24T15:14:21Z',
 'versions': {'quick-version-417d5710f4bd224cecf9cd99c013b92d': {'run': {'state': 'SUCCESS',
                                                                         'run_id': 'quick-worker-3b275d7479a545a09a4e7b217863eb50',
                                                                         'document_id': '7f30c869-a8c7-472a-9bc6-09e30d9f2be9',
                                                                         'body_sha256': '4925742272772bb16095f48a9a6357b88d3df68c20d1729dd08c8f75b257da33',
                                                                         'read_start': 0,
                                                                         'claimed_at': '2026-12-24T15:21:39.783933+00:00',
                                                                         'id': 'quick-version-417d5710f4bd224cecf9cd99c013b92d',
                                                                         'disposition': 'DATA_INSUFFICIENT',
                                                                         'review_id': 'auto-quick-9f71e68ba2e408a6c7c842b5201785a3',
                                                                         'estimated_cost_usd': 0.0,
                                                                         'finished_at': '2026-12-24T15:23:34.125492+00:00'},
                                                                 'review': {'disposition': 'DATA_INSUFFICIENT',
                                                                            'read_end': 4943,
                                                                            'worker_provider': 'local-cpu',
                                                                            'review_id': 'auto-quick-9f71e68ba2e408a6c7c842b5201785a3',
                                                                            'document_id': '7f30c869-a8c7-472a-9bc6-09e30d9f2be9',
                                                                            'body_sha256': '4925742272772bb16095f48a9a6357b88d3df68c20d1729dd08c8f75b257da33',
                                                                            'kind': 'quick',
                                                                            'read_start': 0,
                                                                            'read_complete': True}},
              'quick-version-72b7ad788f2d2bd7acf26cfcc4591cab': {'run': {'state': 'SUCCESS',
                                                                         'run_id': 'quick-worker-3b275d7479a545a09a4e7b217863eb50',
                                                                         'document_id': '803183fa-25de-4dd3-a5cd-f4e6aafabc8b',
                                                                         'body_sha256': 'b4b070807ef8342b9260d0a7e2d822fa9ceb0d09ee51222d47fd7ce2aebd2358',
                                                                         'read_start': 0,
                                                                         'claimed_at': '2026-12-24T15:23:48.525637+00:00',
                                                                         'id': 'quick-version-72b7ad788f2d2bd7acf26cfcc4591cab',
                                                                         'disposition': 'CHANGE',
                                                                         'review_id': 'auto-quick-a4cfb75e9d33e3a9ae0fe528bd8388f5',
                                                                         'estimated_cost_usd': 0.0,
                                                                         'finished_at': '2026-12-24T15:25:42.038757+00:00'},
                                                                 'review': {'disposition': 'CHANGE',
                                                                            'read_end': 5847,
                                                                            'worker_provider': 'local-cpu',
                                                                            'review_id': 'auto-quick-a4cfb75e9d33e3a9ae0fe528bd8388f5',
                                                                            'document_id': '803183fa-25de-4dd3-a5cd-f4e6aafabc8b',
                                                                            'body_sha256': 'b4b070807ef8342b9260d0a7e2d822fa9ceb0d09ee51222d47fd7ce2aebd2358',
                                                                            'kind': 'quick',
                                                                            'read_start': 0,
                                                                            'read_complete': True}},
              'quick-version-f21152bb2d35fef6f920087b18ff0337': {'run': {'state': 'SUCCESS',
                                                                         'run_id': 'quick-worker-3b275d7479a545a09a4e7b217863eb50',
                                                                         'document_id': '860c2f6b-b7d7-483c-81d3-d46305df2a65',
                                                                         'body_sha256': '6f9ea082a04ce9dafb3e69d8e8f63bcff0b8396e19481f75caf796db48fff7e1',
                                                                         'read_start': 0,
                                                                         'claimed_at': '2026-12-24T15:25:57.228258+00:00',
                                                                         'id': 'quick-version-f21152bb2d35fef6f920087b18ff0337',
                                                                         'disposition': 'CHANGE',
                                                                         'review_id': 'auto-quick-c85f0120e1154c27a69cd2363de558b2',
                                                                         'estimated_cost_usd': 0.0,
                                                                         'finished_at': '2026-12-24T15:27:43.493379+00:00'},
                                                                 'review': {'disposition': 'CHANGE',
                                                                            'read_end': 3840,
                                                                            'worker_provider': 'local-cpu',
                                                                            'review_id': 'auto-quick-c85f0120e1154c27a69cd2363de558b2',
                                                                            'document_id': '860c2f6b-b7d7-483c-81d3-d46305df2a65',
                                                                            'body_sha256': '6f9ea082a04ce9dafb3e69d8e8f63bcff0b8396e19481f75caf796db48fff7e1',
                                                                            'kind': 'quick',
                                                                            'read_start': 0,
                                                                            'read_complete': True}},
              'quick-version-337f4e50e2e9e3f6bb22e7228eb5e7bb': {'run': {'state': 'SUCCESS',
                                                                         'run_id': 'quick-worker-3b275d7479a545a09a4e7b217863eb50',
                                                                         'document_id': '86db863c-cdbe-43f1-b242-4b790728d35a',
                                                                         'body_sha256': 'f95474dd65321cf0938f9f6c8387946fba1d39dc5b89daf539c961d9dfa9383c',
                                                                         'read_start': 0,
                                                                         'claimed_at': '2026-12-24T15:27:58.622040+00:00',
                                                                         'id': 'quick-version-337f4e50e2e9e3f6bb22e7228eb5e7bb',
                                                                         'disposition': 'DATA_INSUFFICIENT',
                                                                         'review_id': 'auto-quick-8ab9705e1c9ff018fc8f834a527192fa',
                                                                         'estimated_cost_usd': 0.0,
                                                                         'finished_at': '2026-12-24T15:29:27.986285+00:00'},
                                                                 'review': {'disposition': 'DATA_INSUFFICIENT',
                                                                            'read_end': 3270,
                                                                            'worker_provider': 'local-cpu',
                                                                            'review_id': 'auto-quick-8ab9705e1c9ff018fc8f834a527192fa',
                                                                            'document_id': '86db863c-cdbe-43f1-b242-4b790728d35a',
                                                                            'body_sha256': 'f95474dd65321cf0938f9f6c8387946fba1d39dc5b89daf539c961d9dfa9383c',
                                                                            'kind': 'quick',
                                                                            'read_start': 0,
                                                                            'read_complete': True}},
              'quick-version-75ccee9e66b035b9014401556b9c1ef0': {'run': {'state': 'SUCCESS',
                                                                         'run_id': 'quick-worker-3b275d7479a545a09a4e7b217863eb50',
                                                                         'document_id': '891a47ab-1d07-40e7-82ee-7397eac55ac5',
                                                                         'body_sha256': 'f3ddcf7eaaaf4912249760ebc425b01c530c38c1f9696e0c7578e5801333753e',
                                                                         'read_start': 0,
                                                                         'claimed_at': '2026-12-24T15:29:45.062801+00:00',
                                                                         'id': 'quick-version-75ccee9e66b035b9014401556b9c1ef0',
                                                                         'disposition': 'CHANGE',
                                                                         'review_id': 'auto-quick-69151e432d52b88d3ec59d3abf894b56',
                                                                         'estimated_cost_usd': 0.0,
                                                                         'finished_at': '2026-12-24T15:31:48.394229+00:00'},
                                                                 'review': {'disposition': 'CHANGE',
                                                                            'read_end': 5594,
                                                                            'worker_provider': 'local-cpu',
                                                                            'review_id': 'auto-quick-69151e432d52b88d3ec59d3abf894b56',
                                                                            'document_id': '891a47ab-1d07-40e7-82ee-7397eac55ac5',
                                                                            'body_sha256': 'f3ddcf7eaaaf4912249760ebc425b01c530c38c1f9696e0c7578e5801333753e',
                                                                            'kind': 'quick',
                                                                            'read_start': 0,
                                                                            'read_complete': True}},
              'quick-version-f28a0b37f3858726bbb8e0d2466e492c': {'run': {'state': 'SUCCESS',
                                                                         'run_id': 'quick-worker-3b275d7479a545a09a4e7b217863eb50',
                                                                         'document_id': '8cf3c238-449a-4058-b2c2-a5fe49427f4e',
                                                                         'body_sha256': 'f902429d9f9cb57857d64634f070d554a5b47906f4570e1c91e05ac2135d8b7f',
                                                                         'read_start': 0,
                                                                         'claimed_at': '2026-12-24T15:32:01.492583+00:00',
                                                                         'id': 'quick-version-f28a0b37f3858726bbb8e0d2466e492c',
                                                                         'disposition': 'CHANGE',
                                                                         'review_id': 'auto-quick-27dd245b2a8d84f4fa30d9d147b68a38',
                                                                         'estimated_cost_usd': 0.0,
                                                                         'finished_at': '2026-12-24T15:34:16.246550+00:00'},
                                                                 'review': {'disposition': 'CHANGE',
                                                                            'read_end': 6760,
                                                                            'worker_provider': 'local-cpu',
                                                                            'review_id': 'auto-quick-27dd245b2a8d84f4fa30d9d147b68a38',
                                                                            'document_id': '8cf3c238-449a-4058-b2c2-a5fe49427f4e',
                                                                            'body_sha256': 'f902429d9f9cb57857d64634f070d554a5b47906f4570e1c91e05ac2135d8b7f',
                                                                            'kind': 'quick',
                                                                            'read_start': 0,
                                                                            'read_complete': True}},
              'quick-version-021170aaf8763fda0927204b28e166ac': {'run': {'state': 'SUCCESS',
                                                                         'run_id': 'quick-worker-3b275d7479a545a09a4e7b217863eb50',
                                                                         'document_id': '17a6c9ca-76e5-4b81-8839-96fb6f0cb314',
                                                                         'body_sha256': '5b0f6e73249ae1be38b9fbc80007e39719fd8312c234d35852174bddc9c78092',
                                                                         'read_start': 0,
                                                                         'claimed_at': '2026-12-24T15:34:32.587979+00:00',
                                                                         'id': 'quick-version-021170aaf8763fda0927204b28e166ac',
                                                                         'disposition': 'INCOMPLETE',
                                                                         'review_id': 'auto-quick-2b53bcb792335f95ae06dfc9240175fa',
                                                                         'estimated_cost_usd': 0.0,
                                                                         'finished_at': '2026-12-24T15:36:44.253184+00:00'},
                                                                 'review': {'disposition': 'INCOMPLETE',
                                                                            'read_end': 5580,
                                                                            'worker_provider': 'local-cpu',
                                                                            'review_id': 'auto-quick-2b53bcb792335f95ae06dfc9240175fa',
                                                                            'document_id': '17a6c9ca-76e5-4b81-8839-96fb6f0cb314',
                                                                            'body_sha256': '5b0f6e73249ae1be38b9fbc80007e39719fd8312c234d35852174bddc9c78092',
                                                                            'kind': 'quick',
                                                                            'read_start': 0,
                                                                            'read_complete': False}},
              'quick-version-32e1b6fe03a01197d2101597850f12c6': {'run': {'state': 'SUCCESS',
                                                                         'run_id': 'quick-worker-3b275d7479a545a09a4e7b217863eb50',
                                                                         'document_id': '33685c53-5b40-41c5-91e5-16781aab57a2',
                                                                         'body_sha256': '9c71680abd9af7041f732e6392a706029de0cb4eaab3f3e8308cc6521fd1bc78',
                                                                         'read_start': 0,
                                                                         'claimed_at': '2026-12-24T15:36:57.530307+00:00',
                                                                         'id': 'quick-version-32e1b6fe03a01197d2101597850f12c6',
                                                                         'disposition': 'DATA_INSUFFICIENT',
                                                                         'review_id': 'auto-quick-e3df3b340d79be9753e9544d310494a5',
                                                                         'estimated_cost_usd': 0.0,
                                                                         'finished_at': '2026-12-24T15:39:31.772159+00:00'},
                                                                 'review': {'disposition': 'DATA_INSUFFICIENT',
                                                                            'read_end': 8893,
                                                                            'worker_provider': 'local-cpu',
                                                                            'review_id': 'auto-quick-e3df3b340d79be9753e9544d310494a5',
                                                                            'document_id': '33685c53-5b40-41c5-91e5-16781aab57a2',
                                                                            'body_sha256': '9c71680abd9af7041f732e6392a706029de0cb4eaab3f3e8308cc6521fd1bc78',
                                                                            'kind': 'quick',
                                                                            'read_start': 0,
                                                                            'read_complete': True}},
              'quick-version-4efe02384ce612d3600cf6205132a794': {'run': {'state': 'SUCCESS',
                                                                         'run_id': 'quick-worker-3b275d7479a545a09a4e7b217863eb50',
                                                                         'document_id': '64f045ff-dc52-4a17-97a1-d786d4f34bbc',
                                                                         'body_sha256': '1ab20b828d91ab7a527826e41fc613562bbc5e92740b6c6be232f05c394c487d',
                                                                         'read_start': 0,
                                                                         'claimed_at': '2026-12-24T15:39:45.283644+00:00',
                                                                         'id': 'quick-version-4efe02384ce612d3600cf6205132a794',
                                                                         'disposition': 'CHANGE',
                                                                         'review_id': 'auto-quick-21e719de51685969e11b18c171d9c916',
                                                                         'estimated_cost_usd': 0.0,
                                                                         'finished_at': '2026-12-24T15:42:00.524823+00:00'},
                                                                 'review': {'disposition': 'CHANGE',
                                                                            'read_end': 6058,
                                                                            'worker_provider': 'local-cpu',
                                                                            'review_id': 'auto-quick-21e719de51685969e11b18c171d9c916',
                                                                            'document_id': '64f045ff-dc52-4a17-97a1-d786d4f34bbc',
                                                                            'body_sha256': '1ab20b828d91ab7a527826e41fc613562bbc5e92740b6c6be232f05c394c487d',
                                                                            'kind': 'quick',
                                                                            'read_start': 0,
                                                                            'read_complete': True}},
              'quick-version-f0804c2b1e1b227f0f26914ad4e2fb99': {'run': {'state': 'SUCCESS',
                                                                         'run_id': 'quick-worker-3b275d7479a545a09a4e7b217863eb50',
                                                                         'document_id': '71e669b3-048f-4cb7-9c68-51b87e50ed87',
                                                                         'body_sha256': '16be81ca1dbb98f3ec7e6f2a7bf88cb4404cabc031997d6089734911f1918004',
                                                                         'read_start': 0,
                                                                         'claimed_at': '2026-12-24T15:42:13.881407+00:00',
                                                                         'id': 'quick-version-f0804c2b1e1b227f0f26914ad4e2fb99',
                                                                         'disposition': 'INCOMPLETE',
                                                                         'review_id': 'auto-quick-39ce1284548551382c21d17ba0032deb',
                                                                         'estimated_cost_usd': 0.0,
                                                                         'finished_at': '2026-12-24T15:43:59.202526+00:00'},
                                                                 'review': {'disposition': 'INCOMPLETE',
                                                                            'read_end': 378,
                                                                            'worker_provider': 'local-cpu',
                                                                            'review_id': 'auto-quick-39ce1284548551382c21d17ba0032deb',
                                                                            'document_id': '71e669b3-048f-4cb7-9c68-51b87e50ed87',
                                                                            'body_sha256': '16be81ca1dbb98f3ec7e6f2a7bf88cb4404cabc031997d6089734911f1918004',
                                                                            'kind': 'quick',
                                                                            'read_start': 0,
                                                                            'read_complete': False}}}}

def _reviewed_stale_reader_stop(transport, lock, binding, job, step):
    second = lock.get('owner') == _PARTIAL_STALE_INCIDENT['owner']
    incident = _PARTIAL_STALE_INCIDENT if second else {
        'owner': _STALE_STEP_OWNER, 'claimed_at': _STALE_STEP_CLAIMED,
        'host': _STALE_STEP_HOST, 'job': _STALE_STEP_JOB,
        'job_started': '2026-12-24T06:04:13Z',
        'job_completed': '2026-12-24T08:05:21Z',
        'reader_started': '2026-12-24T07:03:27Z',
    }
    if (lock.get('owner') != incident['owner']
            or lock.get('claimed_at') != incident['claimed_at']
            or binding != incident['host'] or job.get('id') != incident['job']
            or job.get('conclusion') != 'failure'
            or job.get('started_at') != incident['job_started']
            or job.get('completed_at') != incident['job_completed']
            or step.get('number') != 11 or step.get('status') != 'in_progress'
            or step.get('conclusion') is not None or step.get('completed_at') is not None
            or step.get('started_at') != incident['reader_started']):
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
    direct = transport.requester('GET', '/actions/jobs/' + str(incident['job']))
    keys = ('id', 'name', 'run_id', 'run_attempt', 'head_sha', 'status', 'conclusion',
            'started_at', 'completed_at', 'steps')
    if not isinstance(direct, dict) or any(direct.get(k) != job.get(k) for k in keys):
        raise ValueError('terminal job endpoints disagree')
    return job['completed_at'], incident['versions'] if second else None


def _bound_communication_loss_stop(transport, binding, job, step):
    """Independently reconcile stale step metadata for newly bound claims.

    A terminal run, matching attempt and job have already been verified.
    Require the exact GitHub terminal check and an infrastructure annotation,
    not elapsed time, inferred process availability, or a generic failure.
    """
    if (job.get('conclusion') != 'failure'
            or step.get('number') != 11 or step.get('status') != 'in_progress'
            or step.get('conclusion') is not None or step.get('completed_at') is not None):
        raise ValueError('hosted reader step not independently confirmed stopped')
    later = [s for s in job['steps'] if s.get('number', 0) > 11]
    earlier = [s for s in job['steps'] if s.get('number') == 10]
    if (len(earlier) != 1 or earlier[0].get('name') != 'Publish candidate sidecar only'
            or earlier[0].get('status') != 'completed' or earlier[0].get('conclusion') != 'success'
            or earlier[0].get('completed_at') != step.get('started_at')
            or {s['number'] for s in later} != {12, 13, 14, 27, 28} or len(later) != 5
            or any(s.get('status') != 'pending' or s.get('conclusion') is not None
                   or s.get('started_at') is not None or s.get('completed_at') is not None for s in later)):
        raise ValueError('terminal host-loss job sequence differs')
    direct = transport.requester('GET', '/actions/jobs/' + str(job['id']))
    keys = ('id', 'name', 'run_id', 'run_attempt', 'head_sha', 'status', 'conclusion',
            'started_at', 'completed_at', 'steps', 'check_run_url', 'html_url')
    if not isinstance(direct, dict) or any(direct.get(k) != job.get(k) for k in keys):
        raise ValueError('terminal job endpoints disagree')
    repo = getattr(transport, 'repository', '')
    url = job.get('check_run_url')
    match = re.fullmatch(r'https://api[.]github[.]com/repos/' + re.escape(repo)
                         + r'/check-runs/([1-9][0-9]*)', url) if isinstance(url, str) and repo else None
    expected_job_url = f'https://github.com/{repo}/actions/runs/{binding["run_id"]}/job/{job["id"]}'
    if not match or job.get('html_url') != expected_job_url:
        raise ValueError('terminal job check identity missing or invalid')
    check_id = int(match.group(1))
    route = '/check-runs/' + str(check_id)
    check = transport.requester('GET', route)
    if (not isinstance(check, dict) or check.get('id') != check_id
            or check.get('details_url') != expected_job_url
            or any(check.get(k) != job.get(k) for k in
                   ('name', 'head_sha', 'status', 'conclusion', 'started_at', 'completed_at'))):
        raise ValueError('terminal host check does not confirm job metadata')
    output = check.get('output')
    count = output.get('annotations_count') if isinstance(output, dict) else None
    if type(count) is not int or not 1 <= count <= 100:
        raise ValueError('terminal host annotation count unavailable or exceeds proof bound')
    annotations = transport.requester('GET', route + '/annotations?per_page=100')
    if (not isinstance(annotations, list) or len(annotations) != count
            or not any(isinstance(a, dict) and a.get('annotation_level') == 'failure'
                       and isinstance(a.get('message'), str)
                       and a['message'].startswith('The hosted runner lost communication with the server.')
                       for a in annotations)):
        raise ValueError('terminal hosted communication loss not independently confirmed')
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
    partial_incident_versions = None
    bound_host_loss = (stale_step and not pinned and owner not in
                       (_STALE_STEP_OWNER, _PARTIAL_STALE_INCIDENT['owner']))
    if bound_host_loss:
        reader_end = _bound_communication_loss_stop(transport, binding, job, steps[0])
    elif stale_step:
        # This is a conservative upper bound from the terminated hosted job;
        # it is deliberately NOT recorded as the step's completion time.
        reader_end, partial_incident_versions = _reviewed_stale_reader_stop(transport, lock, binding, job, steps[0])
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
            or (stale_step and not bound_host_loss and set(versions) != (set(partial_incident_versions) if partial_incident_versions is not None else _STALE_STEP_VERSIONS))):
        raise ValueError('stopped worker exact version records missing or different')
    for key, version in versions.items():
        if (not key.startswith('quick-version-') or version.get('state') != 'SUCCESS'
                or not claimed_at <= stamp(version.get('finished_at')) <= step_end):
            raise ValueError('uncertain exact version claim remains held')
        review = tracking.get('reviews', {}).get(version.get('review_id'))
        if (not isinstance(review, dict) or review.get('kind') != 'quick'
                or review.get('worker_provider') != 'local-cpu'
                or (stale_step and version.get('estimated_cost_usd') != 0)
                or (stale_step and partial_incident_versions is None and review.get('read_complete') is not True)
                or any(review.get(k) != version.get(k) for k in
                       ('review_id', 'document_id', 'body_sha256', 'read_start'))):
            raise ValueError('saved exact version review missing or different')
        if bound_host_loss:
            body_hash = version.get('body_sha256')
            document_id = version.get('document_id')
            start = version.get('read_start')
            end = review.get('read_end')
            if (not isinstance(body_hash, str) or not re.fullmatch(r'[0-9a-f]{64}', body_hash)
                    or not isinstance(document_id, str) or not document_id
                    or type(start) is not int or start < 0 or type(end) is not int or end <= start
                    or review.get('reader_version') != READER_VERSION
                    or version.get('id') != key
                    or key != 'quick-version-' + _key(document_id, body_hash, READER_VERSION)
                    or version.get('review_id') != 'auto-quick-' + _key(document_id, body_hash, READER_VERSION, start)
                    or review.get('disposition') != version.get('disposition')
                    or review.get('disposition') in (None, 'INCOMPLETE')
                    or not claimed_at <= stamp(version.get('claimed_at')) <= stamp(review.get('reviewed_at'))
                    <= stamp(version.get('finished_at')) <= step_end):
                raise ValueError('bound host-loss exact saved version proof differs')
        if partial_incident_versions is not None:
            expected = partial_incident_versions[key]
            if (any(version.get(k) != v for k, v in expected['run'].items())
                    or review.get('read_complete') is not expected['review']['read_complete']
                    or any(review.get(k) != v for k, v in expected['review'].items())):
                raise ValueError('reviewed partial incident evidence changed')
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
        event['host_reader_stop_proof'] = ('BOUND_TERMINAL_HOST_COMMUNICATION_LOSS' if bound_host_loss
                                           else 'EXACT_TERMINAL_JOB_STALE_STEP')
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
