"""Regression: a GITHUB_TOKEN-dispatched Gate must finalize its own proven receipt.

The finalizer is requested only after upload and still requires completed
Gate 0-6, matching current code, artifact digest and source-archive hashes.
"""
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]
GATE=(ROOT/".github/workflows/bct-recovery.yml").read_text(encoding="utf-8")
ATTEST=(ROOT/".github/workflows/bct-gate-renewal-20261112.yml").read_text(encoding="utf-8")


def test_gate_job_dispatches_finalizer_only_after_successful_artifact_upload():
    storage=GATE.split("  storage:",1)[1]
    assert "      actions: write" in storage
    assert "      contents: write" in storage
    assert "name: bct-recovery-checkpoint-${{ github.run_id }}" in storage
    assert "Dispatch strict actual Gate attestation after successful checkpoint upload" in storage
    assert storage.index("name: bct-recovery-checkpoint-") < storage.index(
        "Dispatch strict actual Gate attestation after successful checkpoint upload")
    assert "success() && github.event_name == 'workflow_dispatch'" in storage
    assert "github.ref == 'refs/heads/main'" in storage
    assert "steps.request.outputs.full_pipeline != 'true'" in storage
    assert "actions/workflows/bct-gate-renewal-20261112.yml/dispatches" in storage
    assert "'gate_run_id':os.environ['GITHUB_RUN_ID']" in storage
    assert "no Gate PASS asserted" in storage


def test_explicit_finalizer_requires_same_completed_real_gate_and_archive_hash():
    assert "  workflow_dispatch:" in ATTEST
    assert "      gate_run_id:" in ATTEST
    assert "        required: true" in ATTEST
    assert "github.event.workflow_run.id || inputs.gate_run_id" in ATTEST
    assert "github.event.workflow_run.head_sha || github.sha" in ATTEST
    assert "os.environ.get('GITHUB_EVENT_NAME') == 'workflow_dispatch'" in ATTEST
    assert "GATE_NOT_COMPLETED_AFTER_FINALIZER_WAIT" in ATTEST
    assert "run.get('status') != 'completed'" in ATTEST
    assert "run.get('conclusion') != 'success'" in ATTEST
    assert "run.get('event') != 'workflow_dispatch'" in ATTEST
    assert "run.get('head_sha') != current['commit']['sha']" in ATTEST
    for binding in (
        "bct-recovery-checkpoint-",
        "GATE_ARTIFACT_HASH_OR_PRODUCER",
        "verify_release(api, receipt, pathlib.Path('.'))",
        "prepare_receipts(API(),run_id,run['head_sha']",
        "GATE_ATOMIC_DUAL_RECEIPT_API_REJECTED",
        "'force':False",
        "GATE_ATOMIC_BOTH_FILES_READBACK_MISMATCH",
    ):
        assert binding in ATTEST
    assert ATTEST.index("verify_release(api, receipt") < ATTEST.index("prepare_receipts(API(),run_id")
    assert ATTEST.index("prepare_receipts(API(),run_id") < ATTEST.index("'/git/refs/heads/main'")


def test_no_approval_from_dispatch_or_unverified_candidate():
    dispatch=GATE.split("Dispatch strict actual Gate attestation after successful checkpoint upload",1)[1]
    assert "no Gate PASS asserted" in dispatch
    assert "BCT_S3_SOURCE_PROOF_PROMOTED" not in dispatch
    assert "publish-private-source" not in ATTEST
    assert ATTEST.index("GATE_RELEASE_RECEIPT_COMMITTED") < ATTEST.index(
        "Resume existing CPU candidate cycle after BOTH Gate receipts")


def test_attested_candidate_dispatch_is_bounded_serial_ten_pilot():
    step=ATTEST.split('Resume existing CPU candidate cycle after BOTH Gate receipts',1)[1].split(
        'Trigger exact attested-main S7 preview',1)[0]
    assert '"native_parallel_reads":"1"' in step
    assert '"native_batch_reads":"10"' in step
    assert 'steps.attest.outputs.published' in step


def _run_post_commit_readback(heads):
    """Execute the actual workflow readback block, without remote writes."""
    import textwrap
    from types import SimpleNamespace

    previous, created = "a" * 40, "b" * 40
    # Extract exactly the block between the already completed PATCH and the
    # byte-by-byte verification that must still happen before publishing.
    body=ATTEST.split("write_api('PATCH','/git/refs/heads/main',",1)[1]
    block=body.split("\n",2)[2].split("              for path,file in files.items():",1)[0]
    calls=[]
    sleeps=[]
    values=iter(heads)

    def api(method, path):
        assert (method,path)==("GET","/branches/main")
        calls.append(path)
        return {"commit":{"sha":next(values)}}

    scope={"api":api,"created":{"sha":created},"run":{"head_sha":previous},
           "time":SimpleNamespace(sleep=sleeps.append)}
    try:
        exec(compile(textwrap.dedent(block),"<actual workflow readback>","exec"),scope)
    except ValueError as error:
        return str(error),calls,sleeps
    return None,calls,sleeps


def test_readback_allows_exact_previous_parent_to_converge_without_rewriting():
    error,calls,sleeps=_run_post_commit_readback(["a"*40,"a"*40,"b"*40])
    assert error is None
    assert len(calls)==3 and len(sleeps)==2


def test_readback_stops_on_unexpected_main_sha_or_bounded_staleness():
    error,calls,sleeps=_run_post_commit_readback(["c"*40])
    assert error=="GATE_ATOMIC_BRANCH_READBACK_MISMATCH"
    assert len(calls)==1 and not sleeps
    error,calls,sleeps=_run_post_commit_readback(["a"*40]*6)
    assert error=="GATE_ATOMIC_BRANCH_READBACK_MISMATCH"
    assert len(calls)==6 and len(sleeps)==5


def test_readback_exact_new_main_is_immediate():
    error,calls,sleeps=_run_post_commit_readback(["b"*40])
    assert error is None
    assert len(calls)==1 and not sleeps
