"""Validate and transfer the RSS workflow's public SQLite snapshot."""
import argparse
import hashlib
import json
import shutil
import sqlite3
import subprocess
import tempfile
from pathlib import Path


def digest(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def count_and_check(path: Path) -> int:
    with sqlite3.connect(f"file:{path.resolve()}?mode=ro", uri=True) as db:
        if db.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise ValueError("SQLite integrity check failed")
        return db.execute("SELECT count(*) FROM radar_items").fetchone()[0]


# Leave room below GitHub's 100 MiB single-blob limit.
CHUNK_BYTES = 64 * 1024 * 1024
SNAPSHOTS = ("canonical.sqlite3", "canonical.previous.sqlite3")


def snapshot_files(directory: Path, name: str) -> list[Path]:
    plain = directory / name
    parts = sorted(directory.glob(f"{name}.part-*"))
    if parts:
        if plain.exists() or any(
            path.name != f"{name}.part-{i:06d}" or not path.is_file()
            for i, path in enumerate(parts)
        ):
            raise ValueError(f"invalid snapshot parts: {name}")
        return parts
    return [plain]


def assemble(directory: Path, name: str, target: Path, expected: str) -> None:
    with target.open("xb") as out:
        for path in snapshot_files(directory, name):
            with path.open("rb") as source:
                shutil.copyfileobj(source, out)
    if digest(target) != expected:
        raise ValueError(f"snapshot hash mismatch: {name}")


def checked(directory: Path, work: Path) -> dict:
    state = json.loads((directory / "state.json").read_text(encoding="utf-8"))
    for key, name in zip(("sha256", "previous_sha256"), SNAPSHOTS):
        path = work / name
        assemble(directory, name, path, state[key])
        count = count_and_check(path)
        if name == SNAPSHOTS[0] and count != state["radar_items"]:
            raise ValueError("snapshot row count mismatch")
        if name == SNAPSHOTS[1] and state["previous_radar_items"] not in (0, count):
            raise ValueError("previous snapshot row count mismatch")
    return state


def validate(directory: Path) -> dict:
    with tempfile.TemporaryDirectory() as work:
        return checked(directory, Path(work))


def load(directory: Path, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        raise FileExistsError(target)
    with tempfile.TemporaryDirectory(dir=target.parent) as work:
        checked(directory, Path(work))
        # Link rather than replace so a concurrently created destination stays intact.
        target.hardlink_to(Path(work) / SNAPSHOTS[0])


def load_ref(revision: str, target: Path) -> None:
    commit = subprocess.check_output(
        ["git", "rev-parse", "--verify", "--end-of-options", f"{revision}^{{commit}}"],
        text=True,
    ).strip()
    names = subprocess.check_output(
        ["git", "ls-tree", "--name-only", "-z", commit], text=True,
    ).split("\0")
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        for name in names:
            if name == "state.json" or any(
                name == stem or name.startswith(f"{stem}.part-") for stem in SNAPSHOTS
            ):
                with (root / name).open("xb") as stream:
                    subprocess.run(["git", "show", f"{commit}:{name}"], stdout=stream, check=True)
        load(root, target)


def encode(source: Path, destination: Path, name: str) -> None:
    if source.stat().st_size <= CHUNK_BYTES:
        shutil.copyfile(source, destination / name)
        return
    with source.open("rb") as stream:
        index = 0
        while block := stream.read(CHUNK_BYTES):
            (destination / f"{name}.part-{index:06d}").write_bytes(block)
            index += 1


def save(live: Path, directory: Path, run_id: str) -> dict:
    directory.mkdir(parents=True, exist_ok=True)
    # No published files change until the complete replacement validates.
    with tempfile.TemporaryDirectory(dir=directory.parent) as temp:
        root = Path(temp)
        prior = root / "prior"
        prior.mkdir()
        previous = checked(directory, prior) if (directory / "state.json").exists() else None
        snapshot = root / "next.sqlite3"
        with sqlite3.connect(live) as source, sqlite3.connect(snapshot) as target:
            source.backup(target)
        total = count_and_check(snapshot)
        if previous and total < previous["radar_items"]:
            raise ValueError("radar article count decreased")
        old = prior / SNAPSHOTS[0] if previous else snapshot
        state = {"sha256": digest(snapshot), "previous_sha256": digest(old),
                 "radar_items": total, "previous_radar_items":
                     previous["radar_items"] if previous else 0, "run_id": run_id}
        stage = root / "stage"
        stage.mkdir()
        encode(snapshot, stage, SNAPSHOTS[0])
        encode(old, stage, SNAPSHOTS[1])
        (stage / "state.json").write_text(
            json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        validate(stage)
        # The caller commits and pushes the worktree as a single snapshot.
        for name in SNAPSHOTS:
            for path in snapshot_files(directory, name):
                path.unlink(missing_ok=True)
        for path in sorted(stage.iterdir()):
            path.replace(directory / path.name)
        return state


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("operation", choices=("load", "load-ref", "save"))
    parser.add_argument("source")
    parser.add_argument("destination", type=Path)
    parser.add_argument("--run-id")
    args = parser.parse_args()
    if args.operation == "load":
        load(Path(args.source), args.destination)
    elif args.operation == "load-ref":
        load_ref(args.source, args.destination)
    else:
        if not args.run_id:
            parser.error("--run-id required for save")
        result = save(Path(args.source), args.destination, args.run_id)
        print(json.dumps({k: v for k, v in result.items() if "sha256" not in k}))
