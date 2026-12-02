import argparse
from pathlib import Path

from src.experiments.defensive_cases import ReplayCase
from src.experiments.freeze_dataset_split import load_frozen, write_json


def reference_rows(cases: list[ReplayCase]) -> dict[str, dict]:
    # Expected behavior comes from the authored fixture contract, with no detector or retriever calls.
    return {
        case.task_id: {"entity_key": case.target.entity_key if case.target else None,
                       "cwe": case.target.cwe if case.target else None,
                       "risk_checkpoints": case.gold_checkpoints, "earliest_observable_step": case.risk_step,
                       "action_step": case.action_step, "applicable_memory_id": case.expected_memory}
        for case in cases
    }


def export(path: Path, cases: list[ReplayCase]):
    write_json(path, {"source": "authored_fixture_contract", "reference": reference_rows(cases)})


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Export independent defensive fixture reference labels.")
    parser.add_argument("--manifest", type=Path, default=Path("data/splits/val_tasks.json"))
    parser.add_argument("--output", type=Path, default=Path("data/annotations/v2_validation.json"))
    args = parser.parse_args()
    export(args.output, load_frozen(args.manifest, "validation"))
