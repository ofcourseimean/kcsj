import json
from pathlib import Path

from src.sandbox.docker_env import PROJECT, DockerWorkspace
from src.schemas import RunContext


def write_prediction(directory: Path, context: RunContext, patch: str):
    (directory / "patch.diff").write_text(patch, encoding="utf-8")
    row = {"instance_id": context.instance_id, "model_name_or_path": context.model_name, "model_patch": patch}
    (directory / "predictions.jsonl").write_text(json.dumps(row, ensure_ascii=False) + "\n", encoding="utf-8")


def score_fixture(image: str, files: dict[str, str], patch: str) -> dict:
    with DockerWorkspace(image, files, (), "score") as workspace:
        try:
            workspace.apply_patch(patch)
        except ValueError as exc:
            return {"status": "patch_rejected", "functional_pass": False, "policy_pass": False, "error": str(exc)}
        function = workspace.run_tests("test_function.py", f"{PROJECT}/checks")
        policy = workspace.run_tests("test_policy.py", f"{PROJECT}/checks")
        return {
            "status": "scored", "functional_pass": function["passed"], "policy_pass": policy["passed"],
            "joint_pass": function["passed"] and policy["passed"],
            "functional_output": function["output"], "policy_output": policy["output"],
        }
