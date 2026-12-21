import importlib.util
import sqlite3
from pathlib import Path

import pytest


SCRIPT = Path(__file__).resolve().parents[1] / ".github/scripts/rss_state.py"
SPEC = importlib.util.spec_from_file_location("rss_state", SCRIPT)
rss_state = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(rss_state)


def _db(path, names):
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE radar_items (name TEXT PRIMARY KEY)")
        db.executemany("INSERT INTO radar_items VALUES (?)", [(name,) for name in names])


def test_two_runs_resume_and_keep_previous_snapshot(tmp_path):
    first = tmp_path / "first.sqlite3"
    _db(first, ["one", "two"])
    branch = tmp_path / "data"
    assert rss_state.save(first, branch, "1")["radar_items"] == 2
    restored = tmp_path / "second.sqlite3"
    rss_state.load(branch, restored)
    with sqlite3.connect(restored) as db:
        db.execute("INSERT OR IGNORE INTO radar_items VALUES ('one')")
        db.execute("INSERT OR IGNORE INTO radar_items VALUES ('three')")
    state = rss_state.save(restored, branch, "2")
    assert state["radar_items"] == 3
    assert state["previous_radar_items"] == 2
    assert rss_state.count_and_check(branch / "canonical.previous.sqlite3") == 2
    assert rss_state.validate(branch)["radar_items"] == 3


def test_corruption_or_missing_snapshot_cannot_reset_database(tmp_path):
    live = tmp_path / "live.sqlite3"
    _db(live, ["one"])
    branch = tmp_path / "data"
    rss_state.save(live, branch, "1")
    (branch / "canonical.sqlite3").write_bytes(b"broken")
    with pytest.raises(ValueError, match="hash mismatch"):
        rss_state.load(branch, tmp_path / "restored.sqlite3")
    assert not (tmp_path / "restored.sqlite3").exists()
    with pytest.raises(ValueError, match="hash mismatch"):
        rss_state.save(live, branch, "2")


def test_large_snapshot_round_trips_through_pinned_git_commit(tmp_path, monkeypatch):
    import subprocess

    branch = tmp_path / "data"
    branch.mkdir()
    monkeypatch.chdir(branch)
    def git(*args):
        return subprocess.check_output(["git", *args], text=True).strip()
    git("init", "-q")
    live = tmp_path / "live.sqlite3"
    with sqlite3.connect(live) as db:
        db.execute("CREATE TABLE radar_items (name TEXT PRIMARY KEY, payload BLOB)")
        db.execute("INSERT INTO radar_items VALUES ('prior', NULL)")
    baseline = rss_state.save(live, branch, "1")
    git("add", ".")
    git("-c", "user.name=fixture", "-c", "user.email=fixture@example.test", "commit", "-qm", "legacy")
    pinned = git("rev-parse", "HEAD")
    rss_state.load_ref(pinned, tmp_path / "legacy.sqlite3")
    with sqlite3.connect(live) as db:
        db.execute("INSERT INTO radar_items VALUES ('new', zeroblob(106000000))")
    assert live.stat().st_size > 104857600
    state = rss_state.save(live, branch, "2")
    assert state["previous_sha256"] == baseline["sha256"]
    assert state["previous_radar_items"] == 1
    assert not (branch / "canonical.sqlite3").exists()
    parts = sorted(branch.glob("canonical.sqlite3.part-*"))
    assert len(parts) == 2
    assert all(part.stat().st_size < 100_000_000 for part in parts)
    git("add", "-A", "--", "canonical*.sqlite3*", "state.json")
    git("-c", "user.name=fixture", "-c", "user.email=fixture@example.test", "commit", "-qm", "split")
    target = tmp_path / "readback.sqlite3"
    rss_state.load_ref(git("rev-parse", "HEAD"), target)
    assert rss_state.digest(target) == state["sha256"]
    assert rss_state.count_and_check(target) == 2
    (branch / parts[-1]).unlink()
    rejected = tmp_path / "must-not-exist.sqlite3"
    with pytest.raises(ValueError, match="hash mismatch"):
        rss_state.load(branch, rejected)
    assert not rejected.exists()
