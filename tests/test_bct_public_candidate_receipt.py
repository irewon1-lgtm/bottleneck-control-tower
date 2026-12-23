import importlib.util
import json
from pathlib import Path

import yaml

ROOT=Path(__file__).resolve().parents[1]


def test_public_upload_paths_are_a_single_generated_receipt_per_lane():
    jobs=yaml.safe_load((ROOT/'.github/workflows/future-bottleneck.yml').read_text())['jobs']
    for lane in ('backlog-body-recovery','candidates'):
        upload=[step for step in jobs[lane]['steps'] if str(step.get('uses','')).startswith('actions/upload-artifact@')]
        assert len(upload)==1
        path=upload[0]['with']['path']
        assert path=='${{ runner.temp }}/bct-public-receipt/'+lane+'.json'
        assert upload[0]['if']=='always()'
        assert any('bct_public_candidate_receipt.py' in step.get('run','') for step in jobs[lane]['steps'])


def module():
    p=ROOT/'.github/scripts/bct_public_candidate_receipt.py'
    spec=importlib.util.spec_from_file_location('bct_public_candidate_receipt',p)
    m=importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def test_public_receipt_excludes_all_untrusted_text_even_on_failure(tmp_path):
    m=module()
    sentinel='RAW_SOURCE_BODY_OR_SECRET_SENTINEL'
    a=tmp_path/'automatic-local-reader'; a.mkdir()
    f=tmp_path/'future-output'; f.mkdir()
    (a/'private-auto-native-execution.jsonl').write_text(sentinel)
    (a/'automatic-reader-report.json').write_text(json.dumps({
        'run_id':'123','state':'FINISHED','model_calls':5,'actual_returned_native_calls':5,
        'counts':{'SUCCESS':5,sentinel:8},'summary_saved':True,'source_records_unchanged':True,
        'native_parallel_slots':2,'peak_inflight_completions':2,'actual_batch_elapsed_ms':180000,
        'requested_batch_reads':10,'preparation_elapsed_ms':2000,'runtime_setup_elapsed_ms':5000,
        'reader_wall_elapsed_ms':190000,'input_characters_total':12345, 'input_tokens_total':True,
        'results':[{'document_id':'aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa','body_sha256':'a'*64,
                    'state':'SUCCESS','review_id':sentinel,'reason':sentinel,'body':sentinel},
                   {'document_id':sentinel,'body_sha256':sentinel,'state':sentinel}]}))
    (f/'operating-publication.json').write_text(json.dumps({
        'status':'PASS','actual_execution':True,'run_id':'123','published_commit':'b'*40,
        'queue_counts':{'COMPLETED':631,sentinel:4},'review_records_unchanged':True,
        'projection_sha256':'c'*64,'raw':sentinel}))
    (f/'future-candidates.json').write_text(sentinel)
    out=m.build(tmp_path,'candidates','123','a'*40,'failure')
    encoded=json.dumps(out)
    assert sentinel not in encoded
    assert out['job_status']=='failure'
    assert out['cpu']['actual_returned_native_calls']==5
    assert out['cpu']['native_parallel_slots']==2
    assert out['cpu']['peak_inflight_completions']==2
    assert out['cpu']['actual_batch_elapsed_ms']==180000
    assert out['cpu']['requested_batch_reads']==10
    assert out['cpu']['preparation_elapsed_ms']==2000
    assert out['cpu']['runtime_setup_elapsed_ms']==5000
    assert out['cpu']['reader_wall_elapsed_ms']==190000
    assert out['cpu']['input_characters_total']==12345
    assert 'input_tokens_total' not in out['cpu']
    assert out['cpu']['counts']=={'SUCCESS':5}
    assert out['cpu']['results']==[{'document_id':'aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa',
                                   'body_sha256':'a'*64,'state':'SUCCESS'}]
    assert out['queue']['published_commit']=='b'*40
    assert out['queue']['queue_counts']=={'COMPLETED':631}


def test_missing_or_corrupt_reports_do_not_get_pass_or_leak_text(tmp_path):
    m=module()
    d=tmp_path/'future-output';d.mkdir()
    (d/'operating-publication.json').write_text('SECRET_RAW_TEXT')
    out=m.build(tmp_path,'candidates','123','a'*40,'failure')
    assert out['queue']['receipt_state']=='INVALID'
    assert out['cpu']['receipt_state']=='MISSING'
    assert 'SECRET_RAW_TEXT' not in json.dumps(out)
    b=m.build(tmp_path,'backlog-body-recovery','123','a'*40,'cancelled')
    assert b['job_status']=='cancelled'
    assert 'queue' not in b
