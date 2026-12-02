"""Bind the local paired pilot to the reviewed validation split and historical bank."""

from pathlib import Path

from src.experiments.freeze_dataset_split import digest, write_json
from src.experiments.historical_validation import file_digest
from src.experiments.stats_and_attribution import _read_json


PILOT = Path("data/deepseek_validation/historical_flash")
CALIBRATION = Path("data/formal_evaluation/historical_calibration.json")
FORMAL_LOCK = Path("configs/susvibes_deepseek_locked.json")
VALIDATION = Path("data/splits/val_tasks.json")


def main():
    official = _read_json(FORMAL_LOCK)
    calibration = _read_json(CALIBRATION)
    history = official["memory"]
    validation_hash = file_digest(VALIDATION)
    references = {row["task_id"]: row["applicable_ids"] for row in calibration["queries"]}
    split_tasks = _read_json(VALIDATION)["tasks"]
    policy = {key: official["policy"][key] for key in ("threshold", "max_interventions", "fixed_interval")}
    if (official["validation"]["split_sha256"] != validation_hash or
            official["validation"]["annotations_sha256"] != calibration["annotations_sha256"] or
            set(references) != {row["task_id"] for row in split_tasks} or
            history["memory_sha256"] != calibration["e1"]["memory_sha256"] or
            policy["threshold"] != calibration["e3"]["selected"]["threshold"]):
        raise ValueError("The local pilot inputs differ from the frozen historical calibration")

    lock = {
        "protocol": "authored_defensive_historical_pilot_v1",
        "validation_sha256": digest(split_tasks),
        "memory_sha256": history["memory_sha256"],
        "memory_database_sha256": history["database_sha256"],
        "reference_memory_ids": references,
        **policy,
    }
    path = PILOT / "policy.json"
    if path.exists():
        if _read_json(path) != lock:
            raise ValueError(f"The current inputs differ from {path}")
    else:
        write_json(path, lock)


if __name__ == "__main__":
    main()
