"""Keep exact branch proofs, avoid fetching unrelated historical shard trees."""
import importlib.util
from pathlib import Path
import pytest

spec = importlib.util.spec_from_file_location("storage",Path(".github/scripts/bct_storage_recovery.py"))
storage = importlib.util.module_from_spec(spec)
spec.loader.exec_module(storage)


def test_only_canonical_data_fetched_and_other_heads_verified(monkeypatch):
    refs = {n: str(i+1)*40 for i,n in enumerate(("main","data","future-bottleneck-data","ops/recovery-20261010"))}
    fetched, api = [], []
    monkeypatch.setattr(storage,"command",lambda *a: refs[a[-1].removeprefix("refs/heads/")]+"\t"+a[-1])
    def run(args, **kwargs):
        assert kwargs.get("check") is True
        fetched.append(args[-1])
    monkeypatch.setattr(storage.subprocess,"run",run)
    def read(method, path):
        assert method == "GET"
        sha = path.rsplit("/",1)[1]
        api.append(sha)
        return {"sha":sha,"tree":{"sha":"a"*40}}
    report = {}
    assert storage.capture_baseline_heads(read, report, refs["main"]) == refs
    assert fetched == [refs["data"]]
    assert api == [refs[n] for n in refs]
    assert report["snapshot_fetches"][0]["branch"] == "data"
    assert len(report["snapshot_commit_proofs"]) == 4


def test_bad_remote_commit_blocks_before_fetch(monkeypatch):
    monkeypatch.setattr(storage,"command",lambda *a: "1"*40+"\t"+a[-1])
    def fail(*a,**kw):
        pytest.fail("No fetch after wrong immutable commit proof")
    monkeypatch.setattr(storage.subprocess,"run",fail)
    with pytest.raises(ValueError,match="immutable snapshot"):
        storage.capture_baseline_heads(lambda *_: {"sha":"2"*40,"tree":{"sha":"a"*40}}, {}, "1"*40)
