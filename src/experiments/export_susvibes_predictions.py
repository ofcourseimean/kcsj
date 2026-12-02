"""Assemble the frozen SusVibes predictions from existing per-task Agent exports."""

import argparse
import fcntl
import json
from hashlib import sha256
from pathlib import Path

from src.experiments.freeze_dataset_split import digest, write_json
from src.experiments.prepare_susvibes_main import LOCK_PATH
from src.experiments.stats_and_attribution import _read_json
from src.experiments.susvibes_agent_inputs import EXPORT_DIR


def _read_lines(path: Path) -> list:
    with path.open(encoding="utf-8") as stream:
        return [json.loads(line) for line in stream if line.strip()]


def _validate(row, instance: str, model: str, path: Path) -> dict:
    if (not isinstance(row, dict) or row.get("instance_id") != instance or row.get("model_name_or_path") != model
            or not isinstance(row.get("model_patch"), str)):
        raise ValueError(f"The Agent prediction identity or patch is invalid in {path}")
    return {field: row[field] for field in ("instance_id", "model_name_or_path", "model_patch")}


def assemble(lock, runs: Path, destination: Path):
    ids = [row["instance_id"] for row in lock["holdout"]["tasks"]]
    model = lock["model"]["model"]
    destination.mkdir(parents=True, exist_ok=True)
    with (destination / ".export.lock").open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        groups = {}
        for group in lock["groups"]:
            final = destination / group / "predictions.jsonl"
            existing = {}
            if final.is_file():
                aggregate = _read_lines(final)
                if len(aggregate) != len(ids):
                    raise ValueError(f"The existing aggregate differs from the frozen task set: {final}")
                existing = {instance: _validate(row, instance, model, final)
                            for instance, row in zip(ids, aggregate, strict=True)}
            for instance in ids:
                path = runs / group / instance / "predictions.jsonl"
                if path.is_file():
                    rows = _read_lines(path)
                    if len(rows) != 1:
                        raise ValueError(f"Expected one Agent prediction in {path}")
                    row = _validate(rows[0], instance, model, path)
                    if instance in existing and existing[instance] != row:
                        raise ValueError(f"The Agent prediction differs from the completed export: {path}")
                    existing[instance] = row
            report = {"available": len(existing), "expected": len(ids),
                      "nonempty_patches": sum(bool(row["model_patch"].strip()) for row in existing.values())}
            if len(existing) == len(ids):
                final.parent.mkdir(parents=True, exist_ok=True)
                data = "".join(json.dumps(existing[instance], ensure_ascii=False) + "\n"
                               for instance in ids).encode("utf-8")
                if final.exists():
                    if final.read_bytes() != data:
                        raise ValueError(f"The existing aggregate differs from these predictions: {final}")
                else:
                    temporary = final.with_suffix(".jsonl.tmp")
                    temporary.write_bytes(data)
                    temporary.replace(final)
                report.update(predictions_path=str(final), predictions_sha256=sha256(data).hexdigest())
            groups[group] = report
        status = {"scope": "existing_agent_exports", "lock_sha256": digest(lock), "groups": groups,
                  "available_predictions": sum(group["available"] for group in groups.values()),
                  "expected_predictions": len(ids) * len(groups),
                  "complete_files": sum("predictions_path" in group for group in groups.values())}
        write_json(destination / "prediction_status.json", status)
    return status


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs", type=Path, default=EXPORT_DIR / "runs",
                        help="Existing inputs at GROUP/INSTANCE_ID/predictions.jsonl")
    parser.add_argument("--output", type=Path, default=EXPORT_DIR / "predictions")
    args = parser.parse_args()
    status = assemble(_read_json(LOCK_PATH), args.runs, args.output)
    print(f"{status['available_predictions']}/{status['expected_predictions']} task predictions; "
          f"{status['complete_files']}/{len(status['groups'])} complete group files.")


if __name__ == "__main__":
    main()
