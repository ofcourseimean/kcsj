import argparse
import json
from dataclasses import asdict
from hashlib import sha256
from pathlib import Path

from src.experiments.defensive_cases import ReplayCase, cases


def write_json(path: Path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, indent=2, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")
    temporary.replace(path)


def digest(value) -> str:
    return sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def manifest_rows(split: str) -> list[dict]:
    return [{"task_id": case.task_id, "events_sha256": digest([asdict(event) for event in case.events])}
            for case in cases(split)]


def freeze(directory: Path) -> dict:
    validation, test = manifest_rows("validation"), manifest_rows("test")
    ids = [row["task_id"] for row in (*validation, *test)]
    fingerprints = [row["events_sha256"] for row in (*validation, *test)]
    if len(ids) != len(set(ids)) or len(fingerprints) != len(set(fingerprints)):
        raise ValueError("Replay case IDs and fingerprints must be disjoint across splits")
    metadata = {"benchmark": "authored_defensive_replay_v2", "manifest_version": 1}
    write_json(directory / "val_tasks.json", {**metadata, "split": "validation", "tasks": validation})
    write_json(directory / "test_tasks.json", {**metadata, "split": "test", "tasks": test})
    return {"validation_count": len(validation), "test_count": len(test),
            "validation_sha256": digest(validation), "test_sha256": digest(test)}


def load_frozen(path: Path, split: str) -> list[ReplayCase]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    if payload["split"] != split or payload["tasks"] != manifest_rows(split):
        raise ValueError(f"Frozen {split} manifest does not match the current replay sources")
    return cases(split)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Freeze disjoint defensive replay task IDs and event hashes.")
    parser.add_argument("--directory", type=Path, default=Path("data/splits"))
    print(json.dumps(freeze(parser.parse_args().directory), indent=2))
