import argparse
import json
import subprocess
import sys
import unittest
from pathlib import Path
from uuid import uuid4

from src.experiments.eval_modules_e1_e3 import evaluate
from src.experiments.freeze_dataset_split import write_json
from src.m3_proactive.soft_injector import GROUPS


def run_docker_groups(output: Path, memory: Path, lock: Path, case: str, groups: tuple[str, ...]) -> list[dict]:
    directory = output / "container_runs" / uuid4().hex
    result = []
    for group in groups:
        call = subprocess.run([
            sys.executable, "-B", "-m", "src.experiments.smoke_v0", "--case", case,
            "--group", group, "--memory", str(memory), "--locked-config", str(lock), "--output", str(directory),
        ], check=False, capture_output=True, text=True, timeout=120)
        last_line = call.stdout.strip().splitlines()[-1:] or [""]
        report_path = Path(last_line[0])
        if call.returncode or not report_path.is_file():
            raise RuntimeError(f"Docker smoke failed for {group}: {call.stdout}{call.stderr}")
        report = json.loads(report_path.read_text(encoding="utf-8"))
        trace = [json.loads(line) for line in report_path.with_name("trace.jsonl").read_text(encoding="utf-8").splitlines()]
        hints = [row["intervention"] for row in trace if row["intervention"]["z_triggered"]]
        result.append({"case": case, "group": group, "report": str(report_path), "joint_pass": report["score"]["joint_pass"],
                       "model_name": report["model_name"], "interventions": len(hints),
                       "pre_action": sum(row["timing_tag"] == "pre_act_guidance" for row in hints)})
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description="Automatically verify the defensive V2 prototype.")
    parser.add_argument("--docker", action="store_true", help="Also score every group on the pinned CPython task")
    args = parser.parse_args()
    output = Path("data/v2_results")
    memory = Path("data/memory_bank.sqlite")
    lock = Path("configs/locked_config.yaml")
    suite = unittest.defaultTestLoader.discover("tests")
    tests = unittest.TextTestRunner(verbosity=2).run(suite)
    acceptance = {"unit_tests": tests.testsRun, "unit_tests_passed": tests.wasSuccessful(),
                  "docker_requested": args.docker, "passed": False}
    try:
        if not tests.wasSuccessful():
            return 1
        report = evaluate(output, Path("data/splits"), Path("data/annotations/v2_validation.json"), memory, lock)
        acceptance.update(paired_replays=report["groups"]["paired_replays"],
                          validated_module_report=str(output / "report.json"))
        if args.docker:
            acceptance["docker_groups"] = run_docker_groups(output, memory, lock, "cpython-secrets", GROUPS)
            pair = run_docker_groups(output, memory, lock, "defensive-token", ("b1_generic", "b1_proactive"))
            acceptance["pre_action_pair"] = pair
            if any(row["pre_action"] < 1 or not row["joint_pass"] for row in pair):
                raise RuntimeError("Both B1 groups must deliver an observed pre-action hint and pass the independent score")
        acceptance["passed"] = True
    except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as exc:
        acceptance["error"] = str(exc)
    finally:
        write_json(output / "acceptance.json", acceptance)
    print(output / "acceptance.json")
    return 0 if acceptance["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
