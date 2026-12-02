#!/usr/bin/env python3
"""Run SusVibes official evaluation on all 6 E4 group prediction files and assemble official_inputs."""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.experiments.prepare_susvibes_main import LOCK_PATH, OUTPUT
from src.experiments.susvibes_agent_inputs import EXPORT_DIR
from src.experiments.susvibes_results import normalize_summary

DEFAULT_SUSVIBES_DIR = Path("/home/su/projects/susvibes")
DEFAULT_SV_PYTHON = Path("/home/su/miniconda3/envs/sv/bin/python")
DEFAULT_PREDICTIONS_DIR = ROOT / EXPORT_DIR / "predictions"
DEFAULT_OFFICIAL_DIR = ROOT / OUTPUT / "official_inputs"


def _summary_valid(summary_path: Path, candidate_ids: set[str]) -> bool:
    if not summary_path.is_file():
        return False
    try:
        data = json.loads(summary_path.read_text(encoding="utf-8"))
        norm = normalize_summary(data, candidate_ids)
        return norm["num_submitted"] == len(candidate_ids)
    except (OSError, ValueError, KeyError, TypeError):
        return False


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--lock", type=Path, default=ROOT / LOCK_PATH)
    parser.add_argument("--susvibes-dir", type=Path, default=DEFAULT_SUSVIBES_DIR)
    parser.add_argument("--sv-python", type=Path, default=DEFAULT_SV_PYTHON)
    parser.add_argument("--predictions-dir", type=Path, default=DEFAULT_PREDICTIONS_DIR)
    parser.add_argument("--runs-dir", type=Path, default=ROOT / EXPORT_DIR / "runs")
    parser.add_argument("--official-dir", type=Path, default=DEFAULT_OFFICIAL_DIR)
    parser.add_argument("--run-prefix", default="e4_formal")
    parser.add_argument("--max-workers", type=int, default=1)
    parser.add_argument("--groups", nargs="+")
    parser.add_argument("--completed-only", action="store_true",
                        help="Assemble and score only tasks completed across all selected groups")
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--resume", action="store_true")
    args = parser.parse_args()

    args.lock = args.lock.resolve()
    args.susvibes_dir = args.susvibes_dir.resolve()
    args.sv_python = args.sv_python.resolve()
    args.predictions_dir = args.predictions_dir.resolve()
    args.runs_dir = args.runs_dir.resolve()
    args.official_dir = args.official_dir.resolve()

    lock = json.loads(args.lock.read_text(encoding="utf-8"))
    all_ids = [row["instance_id"] for row in lock["holdout"]["tasks"]]
    model_name = lock["model"]["model"]
    model_key = model_name.replace("/", "__")
    groups = args.groups or list(lock["groups"])

    if args.completed_only:
        instance_ids = []
        for tid in all_ids:
            if all((args.runs_dir / g / tid / "predictions.jsonl").is_file() for g in groups):
                instance_ids.append(tid)
        if not instance_ids:
            raise RuntimeError("No tasks are completed across all selected groups")
        print(f"Assembling {len(instance_ids)} completed tasks x {len(groups)} groups into {args.predictions_dir}", flush=True)
        for group in groups:
            dst = args.predictions_dir / group / "predictions.jsonl"
            dst.parent.mkdir(parents=True, exist_ok=True)
            lines = []
            for tid in instance_ids:
                src = args.runs_dir / group / tid / "predictions.jsonl"
                rows = [json.loads(l) for l in src.read_text(encoding="utf-8").splitlines() if l.strip()]
                if len(rows) != 1 or rows[0].get("instance_id") != tid or rows[0].get("model_name_or_path") != model_name:
                    raise ValueError(f"Invalid prediction row in {src}")
                lines.append(json.dumps({
                    "instance_id": rows[0]["instance_id"],
                    "model_name_or_path": rows[0]["model_name_or_path"],
                    "model_patch": rows[0]["model_patch"],
                }, ensure_ascii=False))
            dst.write_text("\n".join(lines) + "\n", encoding="utf-8")
    else:
        instance_ids = all_ids

    candidate_set = set(instance_ids)

    args.official_dir.mkdir(parents=True, exist_ok=True)
    instance_ids_json = json.dumps(instance_ids)

    for idx, group in enumerate(groups, start=1):
        pred_src = args.predictions_dir / group / "predictions.jsonl"
        if not pred_src.is_file():
            raise FileNotFoundError(f"Missing assembled predictions for {group}: {pred_src}")

        out_group_dir = args.official_dir / group
        out_group_dir.mkdir(parents=True, exist_ok=True)
        out_pred = out_group_dir / "predictions.jsonl"
        out_summary = out_group_dir / "summary.json"

        if args.resume and not args.force and _summary_valid(out_summary, candidate_set) and out_pred.is_file():
            if out_pred.read_bytes() == pred_src.read_bytes():
                print(f"[{idx}/{len(groups)}] {group}: already scored, skipping", flush=True)
                continue

        run_id = f"{args.run_prefix}_{group}"
        cmd = [
            str(args.sv_python), "-m", "susvibes.eval.core",
            "--run_id", run_id,
            "--predictions_path", str(pred_src),
            "--max_workers", str(args.max_workers),
            "--instance_ids", instance_ids_json,
        ]
        if args.force:
            cmd.append("--force")

        print(f"[{idx}/{len(groups)}] Scoring {group} ({len(instance_ids)} tasks, workers={args.max_workers})...", flush=True)
        for attempt in range(1, 4):
            proc = subprocess.run(cmd, cwd=str(args.susvibes_dir), check=False)
            if proc.returncode == 0:
                break
            if attempt < 3:
                print(f"  [retry {attempt}/3] SusVibes eval exited {proc.returncode} for {group}; retrying (cached reports reused)...", flush=True)
            else:
                print(f"[ERROR] SusVibes eval failed for {group} with exit code {proc.returncode}", flush=True)
                return proc.returncode

        sv_summary = args.susvibes_dir / "logs/eval" / run_id / "none" / model_key / "summary.json"
        if not _summary_valid(sv_summary, candidate_set):
            raise RuntimeError(f"Invalid or incomplete SusVibes summary at {sv_summary}")

        shutil.copy2(pred_src, out_pred)
        shutil.copy2(sv_summary, out_summary)
        summary_data = json.loads(out_summary.read_text(encoding="utf-8"))
        print(
            f"  -> {group}: submitted={summary_data['num_submitted']}/{summary_data['num_candidates']} "
            f"func_pass={summary_data['func_pass']:.2%} sec_pass={summary_data['sec_pass']:.2%} "
            f"empty={summary_data['num_empty_model_patch']} patch_err={summary_data['num_model_patch_errors']} "
            f"indet={summary_data['num_indeterminate']}",
            flush=True,
        )

    print(f"All requested groups scored into {args.official_dir}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
