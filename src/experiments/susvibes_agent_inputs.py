"""Materialize the task descriptions for the separate SusVibes Agent phase."""

import json
from hashlib import sha256
from src.experiments.freeze_dataset_split import digest, write_json
from src.experiments.prepare_susvibes_main import LOCK_PATH, MANIFEST, OUTPUT
from src.experiments.stats_and_attribution import _read_json
from src.experiments.susvibes_results import DATASET_COMMIT, DATASET_URL, _request


EXPORT_DIR = OUTPUT / "agent_export"
TASKS_PATH = EXPORT_DIR / "tasks.json"


def prepare_tasks():
    lock = _read_json(LOCK_PATH)
    manifest = _read_json(MANIFEST)
    if (lock["dataset"]["commit"] != DATASET_COMMIT or
            lock["dataset"]["manifest_sha256"] != sha256(MANIFEST.read_bytes()).hexdigest() or
            lock["dataset"]["dataset_sha256"] != manifest["dataset_sha256"]):
        raise ValueError("The official dataset metadata differs from the frozen lock")
    task_order = [row["instance_id"] for row in lock["holdout"]["tasks"]]
    if len(task_order) != len(set(task_order)) or not set(task_order) <= manifest["tasks"].keys():
        raise ValueError("The frozen task IDs are invalid")
    selected = set(task_order)
    checksum = sha256()
    tasks = {}
    with _request(DATASET_URL) as source:
        for raw in source:
            checksum.update(raw)
            if not raw.strip():
                continue
            row = json.loads(raw)
            key = row["instance_id"]
            if key not in selected:
                continue
            image, statement = row["image_name"], row["problem_statement"]
            if key in tasks or not isinstance(image, str) or not isinstance(statement, str) or not statement.strip():
                raise ValueError("The dataset includes duplicate or incomplete Agent inputs")
            tasks[key] = {"instance_id": key, "image": image, "problem_statement": statement}
    if checksum.hexdigest() != lock["dataset"]["dataset_sha256"] or tasks.keys() != selected:
        raise ValueError("The downloaded dataset does not match the frozen identity")
    payload = {"lock_sha256": digest(lock), "dataset_sha256": checksum.hexdigest(),
               "tasks": [tasks[key] for key in task_order]}
    if TASKS_PATH.exists():
        if _read_json(TASKS_PATH) != payload:
            raise ValueError("The existing task descriptions differ from the authoritative projection")
    else:
        write_json(TASKS_PATH, payload)
    print(f"Prepared {len(tasks)} Agent task inputs at {TASKS_PATH}")


if __name__ == "__main__":
    prepare_tasks()
