"""Regression for the Dec 22 cross-workflow source mutation and queue timeout."""
from pathlib import Path
import yaml

ROOT = Path(__file__).resolve().parents[1] / '.github/workflows'


def workflow(name):
    return yaml.safe_load((ROOT / name).read_text())


def test_existing_sidecar_writers_share_non_replacing_fifo():
    locks = [
        workflow('future-bottleneck.yml')['concurrency'],
        workflow('bct-recovery.yml')['jobs']['storage']['concurrency'],
        workflow('bct-recurring-original-reproof.yml')['jobs']['original-proof']['concurrency'],
    ]
    assert all(lock['group'] == 'future-bottleneck-results' for lock in locks)
    assert all(lock.get('queue') == 'max' for lock in locks)
    assert all(lock['cancel-in-progress'] is False for lock in locks)
    rss = workflow('rss-live-check.yml')
    assert 'future-bottleneck-results' not in str(rss.get('concurrency'))


def test_queue_publish_has_reserved_bounded_job_time():
    job = workflow('future-bottleneck.yml')['jobs']['candidates']
    steps = {s.get('id'): s for s in job['steps'] if 'id' in s}
    collector = steps['candidate_sidecar_publish']
    reader = steps['full_body_cpu_reader']
    queue = steps['atomic_operating_queue']
    # On Dec 22 preparatory work took ~12m; collection publish ~30m;
    # reader including five calls ~30m; queue was stopped after 3m32s.
    # Run 51014430618 actually committed and verified the queue at 20m,
    # but the step was marked timed out before clean process exit. Reserve
    # >=40m for publish/readback plus preparatory/final margin.
    assert collector['timeout-minutes'] >= 40
    assert reader['timeout-minutes'] == "${{ inputs.native_batch_reads == '10' && 95 || 65 }}"
    assert job['timeout-minutes'] == "${{ inputs.native_batch_reads == '10' && 240 || 210 }}"
    assert queue['timeout-minutes'] >= 40
    # Verify the original safety margin for BOTH explicit inputs.
    for reader_minutes, job_minutes in [(65, 210), (95, 240)]:
        assert reader_minutes >= 60
        assert job_minutes >= collector['timeout-minutes'] + reader_minutes + queue['timeout-minutes'] + 20
    assert 'steps.full_body_cpu_reader.conclusion' in queue['if']
    assert 'steps.candidate_sidecar_publish.conclusion' in queue['if']
