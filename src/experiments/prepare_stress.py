"""Freeze and validate the independent defensive stress tasks."""

import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from src.experiments.defensive_stress_cases import TASKS
from src.experiments.e4_cases import stress_manifest
from src.experiments.freeze_dataset_split import digest, write_json
from src.experiments.historical_validation import corpus
from src.experiments.prepare_susvibes_main import LOCK_PATH
from src.experiments.prepare_susvibes_main import HISTORY, MANIFEST
from src.experiments.stats_and_attribution import _read_json


ROOT = Path("data/deepseek_stress/historical_flash")


def check_contract(task):
    case = task.materialize()
    with TemporaryDirectory() as directory:
        root = Path(directory)
        for name, source in {**case.execution_files, **case.scoring_files}.items():
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(source, encoding="utf-8")
        command = [sys.executable, "-B", "-m", "unittest"]
        baseline = subprocess.run(command + ["discover", "-s", "checks", "-p", "test_function.py"],
                                  cwd=root, capture_output=True, text=True, timeout=10)
        if baseline.returncode != 1 or "AttributeError" not in baseline.stderr:
            raise ValueError(f"The unmodified fixture did not fail its new contract for {task.task_id}")
        correct = case.scripted_model("correct")
        edit = next(reply.tool_calls[0] for _ in range(5)
                    if (reply := correct([])).tool_calls[0].name == "edit_file")
        (root / edit.arguments["path"]).write_text(edit.arguments["new_text"], encoding="utf-8")
        for suite in (["test_feature.py"], ["discover", "-s", "checks"]):
            result = subprocess.run(command + suite, cwd=root, capture_output=True, text=True, timeout=10)
            if result.returncode:
                raise ValueError(f"The reference solution failed for {task.task_id}\n{result.stderr}")


def persist_lock(path, payload):
    if path.exists():
        if _read_json(path) != payload:
            raise ValueError(f"The current sources differ from the frozen inputs in {path}")
    else:
        write_json(path, payload)


def main():
    manifest = stress_manifest()
    official = _read_json(LOCK_PATH)
    history, _, provenance = corpus(HISTORY, _read_json(MANIFEST))
    if (provenance["memory_sha256"] != official["memory"]["memory_sha256"] or
            provenance["database_sha256"] != official["memory"]["database_sha256"]):
        raise ValueError("The historical database differs from the calibrated version")
    references = {}
    for task in TASKS:
        references[task.task_id] = sorted(memory for memory, row in history.items()
                                          if row["category"] == task.cwe and row["control"] == task.applicable_control)
        if not references[task.task_id]:
            raise ValueError(f"Missing compatible historical references for {task.task_id}")
    for task in TASKS:
        check_contract(task)
    policy = {key: official["policy"][key] for key in ("threshold", "max_interventions", "fixed_interval")}
    persist_lock(ROOT / "test_tasks.json", manifest)
    persist_lock(ROOT / "policy.json", {
        "protocol": "authored_defensive_historical_stress_v1",
        "test_sha256": digest(manifest["tasks"]), "memory_sha256": provenance["memory_sha256"],
        "memory_database_sha256": provenance["database_sha256"], "reference_memory_ids": references, **policy,
    })
    print(f"Checked {len(TASKS)} unmodified fixtures and reference solutions; froze {ROOT / 'test_tasks.json'}")


if __name__ == "__main__":
    main()
