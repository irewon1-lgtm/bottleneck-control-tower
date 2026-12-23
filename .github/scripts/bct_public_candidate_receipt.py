"""Build source-free public run metadata. Never copy source files or arbitrary report text."""
import argparse
import json
import os
from pathlib import Path
import re

STATES = ("SUCCESS", "ERROR", "BLOCKED", "CANCELLED", "SKIPPED", "FINISHED", "BUSY", "RUNNING", "FAIL", "PASS")
QUEUE = ("PENDING", "PROCESSING", "COMPLETED", "SOURCE_WAIT", "EVIDENCE_WAIT", "FAILED", "RETRY_SCHEDULED")
SHA40 = re.compile(r"[0-9a-f]{40}")
SHA64 = re.compile(r"[0-9a-f]{64}")
DOCUMENT_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


def numbers(data, keys):
    return {k: data[k] for k in keys if type(data.get(k)) is int and 0 <= data[k] <= 10**12}


def boolean_fields(data, keys):
    return {k: data[k] for k in keys if type(data.get(k)) is bool}


def nested_numbers(data, key, allowed):
    val=data.get(key)
    return numbers(val, allowed) if isinstance(val,dict) else {}


def fixed_text(data, key, pattern):
    val=data.get(key)
    return {key:val} if isinstance(val,str) and pattern.fullmatch(val) else {}


def read_report(path, run_id):
    if not path.is_file():
        return {"receipt_state":"MISSING"},{}
    try:
        if path.stat().st_size>4*1024*1024:
            raise ValueError("report size")
        raw=json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw,dict) or str(raw.get("run_id"))!=run_id:
            raise ValueError("report run")
    except (ValueError,OSError,UnicodeError):
        return {"receipt_state":"INVALID"},{}
    return {"receipt_state":"PRESENT"},{**raw}


def cpu_report(path, run_id):
    safe,raw=read_report(path,run_id)
    if raw.get("state") in STATES:
        safe["state"]=raw["state"]
    safe.update(numbers(raw,("actual_returned_native_calls","model_calls","paid_fallback_calls","completed_delta","attempted","duplicate_auto_reviews",
                             "native_parallel_slots","peak_inflight_completions","actual_batch_elapsed_ms",
                             "requested_batch_reads","preparation_elapsed_ms","runtime_setup_elapsed_ms",
                             "reader_wall_elapsed_ms","input_characters_total","input_tokens_total","output_tokens_total")))
    safe.update(boolean_fields(raw,("summary_saved","source_records_unchanged")))
    safe["counts"]=nested_numbers(raw,"counts",STATES)
    rows=raw.get("results")
    safe["results"]=[]
    if isinstance(rows,list):
        for row in rows[:50]:
            if not isinstance(row,dict) or row.get("state") not in STATES:
                continue
            item={**fixed_text(row,"document_id",DOCUMENT_ID),**fixed_text(row,"body_sha256",SHA64)}
            if len(item)==2:
                safe["results"].append({**item,"state":row["state"]})
    return safe


def publication_report(path, run_id):
    safe,raw=read_report(path,run_id)
    if raw.get("status") in ("PASS","FAIL"):
        safe["status"]=raw["status"]
    safe.update(fixed_text(raw,"published_commit",SHA40))
    safe.update(fixed_text(raw,"projection_sha256",SHA64))
    safe.update(numbers(raw,("queue_total","failed_versions_preserved")))
    safe.update(boolean_fields(raw,("actual_execution","review_records_unchanged")))
    safe["queue_counts"]=nested_numbers(raw,"queue_counts",QUEUE)
    return safe


def build(root, lane, run_id, head_sha, job_status):
    if (lane not in ("candidates","backlog-body-recovery") or not re.fullmatch(r"[0-9]{1,24}",run_id)
        or not SHA40.fullmatch(head_sha) or job_status not in ("success","failure","cancelled","skipped")):
        raise ValueError("invalid public receipt identity")
    out={"format":"bct-source-free-candidate-receipt-v1","run_id":run_id,"code_sha":head_sha,
         "lane":lane,"job_status":job_status,"raw_sources_included":False}
    if lane=="candidates":
        out["cpu"]=cpu_report(root/"automatic-local-reader"/"automatic-reader-report.json",run_id)
        out["queue"]=publication_report(root/"future-output"/"operating-publication.json",run_id)
    else:
        # These are local prepared batch files, NOT evidence of remote save.
        out["prepared_batch_files"]=len(list((root/"recovery-output").glob("collection-change-*.json")))
    return out


def main():
    p=argparse.ArgumentParser()
    p.add_argument("--lane",required=True,choices=("candidates","backlog-body-recovery"))
    args=p.parse_args()
    root=Path(os.environ["RUNNER_TEMP"])
    receipt=build(root,args.lane,os.environ["GITHUB_RUN_ID"],os.environ["GITHUB_SHA"],os.environ["BCT_JOB_STATUS"])
    output=root/"bct-public-receipt"/(args.lane+".json")
    output.parent.mkdir(parents=True,exist_ok=True)
    output.write_text(json.dumps(receipt,sort_keys=True)+"\n",encoding="utf-8")


if __name__=="__main__":
    main()
