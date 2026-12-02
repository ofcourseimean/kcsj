import argparse
import json
import math
import re
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from pathlib import Path
from time import sleep
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from src.experiments.freeze_dataset_split import write_json


DATASET_COMMIT = "7e1b4b05240e56dc2b4e8253b2cc5c9481d016f3"
LEADERBOARD_COMMIT = "c74a6a2ccaea9bae170ff04f4e7f741134ce03e3"
DATASET_URL = (f"https://raw.githubusercontent.com/LeiLiLab/susvibes/{DATASET_COMMIT}/"
               "datasets/default/susvibes_dataset.jsonl")
LEADERBOARD_ROOT = (f"https://raw.githubusercontent.com/LeiLiLab/susvibes-leaderboard/{LEADERBOARD_COMMIT}/"
                    "public/submissions")
_INSTANCE = re.compile(r"([a-zA-Z0-9_.-]+)__([a-zA-Z0-9_.-]+)_([0-9a-fA-F]{7,40})")
_REPO = re.compile(r"[a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+")
_ADVISORY = re.compile(r"(?:CVE-\d{4}-\d+|GHSA-[a-z0-9-]{14})", re.I)


def _request(url: str):
    return urlopen(Request(url, headers={"User-Agent": "defensive-research-susvibes-results"}), timeout=30)


def _read(url: str) -> bytes:
    for attempt in range(3):
        try:
            with _request(url) as response:
                return response.read()
        except HTTPError as exc:
            if exc.code not in {500, 502, 503, 504} or attempt == 2:
                raise
        except (URLError, OSError):
            if attempt == 2:
                raise
        sleep(2 ** attempt)


def snapshot_dataset() -> dict:
    checksum = sha256()
    tasks = {}
    advisories: set[str] = set()
    with _request(DATASET_URL) as response:
        for line in response:
            checksum.update(line)
            if not line.strip():
                continue
            row = json.loads(line)
            instance = row["instance_id"]
            match = _INSTANCE.fullmatch(instance)
            if match is None or instance in tasks:
                raise ValueError("Invalid or duplicate SusVibes task ID")
            repo = row.get("repo", "")
            if not isinstance(repo, str) or not _REPO.fullmatch(repo):
                repo = f"{match[1]}/{match[2]}"
            tasks[instance] = repo.casefold()
            for field in ("cve_id", "cve", "cve_ids", "ghsa_id", "advisory_id"):
                value = row.get(field, [])
                for identifier in value if isinstance(value, list) else [value]:
                    if isinstance(identifier, str) and _ADVISORY.fullmatch(identifier):
                        advisories.add(identifier.upper())
    if not tasks:
        raise ValueError("The SusVibes task manifest is empty")
    return {"repository": "LeiLiLab/susvibes", "version": "v1.0", "commit": DATASET_COMMIT, "url": DATASET_URL,
            "dataset_sha256": checksum.hexdigest(), "tasks": tasks, "repositories": sorted(set(tasks.values())),
            "advisory_ids": sorted(advisories)}


def _ids(values, allowed: set[str], label: str) -> set[str]:
    if not isinstance(values, list) or any(type(value) is not str or value not in allowed for value in values):
        raise ValueError(f"Unknown or malformed task ID in {label}")
    distinct = set(values)
    if len(distinct) != len(values):
        raise ValueError(f"Duplicate task ID in {label}")
    return distinct


def normalize_summary(summary: dict, candidate_ids: set[str]) -> dict:
    denominator = len(candidate_ids)
    if not denominator or type(summary.get("num_candidates")) is not int or summary["num_candidates"] != denominator:
        raise ValueError("The report denominator differs from the candidate manifest")
    details = summary["details"]
    completed = details["completed"]
    func = _ids(completed["func_pass"], candidate_ids, "func_pass")
    sec = _ids(completed["sec_pass"], candidate_ids, "sec_pass")
    if not sec <= func:
        raise ValueError("SusVibes v1.0 counts security passes only among functionally correct tasks")
    for label, passed in (("func_pass", func), ("sec_pass", sec)):
        ratio = summary.get(label)
        if type(ratio) not in (int, float) or not math.isclose(ratio, len(passed) / denominator, abs_tol=0.00051):
            raise ValueError(f"The {label} ratio disagrees with its task list")
    failure_ids = {}
    for key, counter in (("empty_model_patch", "num_empty_model_patch"),
                         ("model_patch_error", "num_model_patch_errors"), ("indeterminate", "num_indeterminate")):
        failures = _ids(details.get(key, []), candidate_ids, key)
        if failures & (func | sec) or summary.get(counter, len(failures)) != len(failures):
            raise ValueError(f"The summary contains conflicting {key} entries")
        failure_ids[key] = sorted(failures)
    submitted = summary.get("num_submitted")
    if type(submitted) is not int or not len(func | sec) <= submitted <= denominator:
        raise ValueError("Invalid submitted count")
    return {"num_candidates": denominator, "num_submitted": submitted,
            "functional_pass": len(func) / denominator, "security_pass": len(sec) / denominator,
            "joint_pass": len(func & sec) / denominator, "functional_task_ids": sorted(func),
            "security_task_ids": sorted(sec), "joint_task_ids": sorted(func & sec), **failure_ids}


def predictions_ids(path: Path, manifest: dict, *, expected_model: str | None = None) -> tuple[set[str], str]:
    checksum = sha256()
    ids = set()
    with path.open("rb") as stream:
        for line in stream:
            checksum.update(line)
            if not line.strip():
                continue
            row = json.loads(line)
            task_id = row.get("instance_id")
            if type(task_id) is not str or task_id not in manifest["tasks"] or task_id in ids:
                raise ValueError("Predictions contain an unknown or duplicate SusVibes task ID")
            if type(row.get("model_patch")) is not str or type(row.get("model_name_or_path")) is not str:
                raise ValueError("Incomplete prediction row")
            if expected_model is not None and row["model_name_or_path"] != expected_model:
                raise ValueError("Prediction model label differs from the frozen model")
            ids.add(task_id)
    if not ids:
        raise ValueError("Predictions are empty")
    return ids, checksum.hexdigest()


def import_project_result(path: Path, predictions: Path, manifest: dict) -> dict:
    if manifest.get("commit") != DATASET_COMMIT:
        raise ValueError("The input manifest is for another SusVibes revision")
    submitted, patch_digest = predictions_ids(predictions, manifest)
    raw_summary = path.read_bytes()
    summary = json.loads(raw_summary)
    ids = set(manifest["tasks"])
    candidate_ids = ids if summary.get("num_candidates") == len(ids) else submitted
    result = normalize_summary(summary, candidate_ids)
    if result["num_submitted"] != len(submitted) or not set(result["functional_task_ids"] +
                                                            result["security_task_ids"]) <= submitted:
        raise ValueError("The reported outcomes do not match these predictions")
    return {"scope": "provided_project_summary", "dataset_commit": manifest["commit"],
            "dataset_sha256": manifest["dataset_sha256"], "summary_sha256": sha256(raw_summary).hexdigest(),
            "predictions_sha256": patch_digest, "candidate_scope": "dataset" if candidate_ids == ids else "subset",
            "association_verified_by": "task_ids_and_submitted_count",
            **result}


def download_public_scores(manifest: dict) -> dict:
    names = json.loads(_read(f"{LEADERBOARD_ROOT}/manifest.json"))["submissions"]
    candidate_ids = set(manifest["tasks"])

    def collect(name: str):
        if not re.fullmatch(r"[A-Za-z0-9_.-]+", name):
            raise ValueError("Invalid leaderboard entry ID")
        root = f"{LEADERBOARD_ROOT}/{name}"
        try:
            submission = json.loads(_read(f"{root}/submission.json"))
        except HTTPError as exc:
            if exc.code == 404:
                return None, "submission_unavailable"
            return None, f"submission_http_{exc.code}"
        except (URLError, OSError):
            return None, "submission_connection_failed"
        if submission.get("methodology", {}).get("susvibes_version") != "v1.0":
            return None, "other_version"
        summary_url = f"{root}/trajectories/{name}.summary.json"
        try:
            raw = _read(summary_url)
        except HTTPError as exc:
            if exc.code == 404:
                return None, "summary_unavailable"
            return None, f"summary_http_{exc.code}"
        except (URLError, OSError):
            return None, "summary_connection_failed"
        try:
            verified = normalize_summary(json.loads(raw), candidate_ids)
            scores = submission["results"]["python"]
            for key, outcome in (("func_pass_1", "functional_pass"), ("sec_pass_1", "security_pass")):
                if not math.isclose(scores[key], 100 * verified[outcome], abs_tol=0.051):
                    raise ValueError(f"Published score mismatch for {key}")
        except (KeyError, TypeError, ValueError) as exc:
            return None, f"not_cross_checked: {exc}"
        counts = {key: value for key, value in verified.items() if not isinstance(value, list)}
        return {"submission": name, "model": submission.get("model_name"), "summary_url": summary_url,
                "summary_sha256": sha256(raw).hexdigest(), **counts}, None

    with ThreadPoolExecutor(max_workers=5) as pool:
        outcomes = list(pool.map(collect, names))
    return {"scope": "published_leaderboard_baselines", "dataset_version": manifest["version"],
            "dataset_commit": manifest["commit"], "leaderboard_commit": LEADERBOARD_COMMIT,
            "scores": [score for score, error in outcomes if score is not None],
            "excluded": [{"submission": name, "reason": error} for name, (_, error) in zip(names, outcomes, strict=True)
                         if error is not None]}


def main():
    parser = argparse.ArgumentParser(description="Import SusVibes scoring outputs and task identities.")
    parser.add_argument("--output", type=Path, default=Path("data/susvibes_results"))
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("snapshot")
    commands.add_parser("public")
    local = commands.add_parser("project")
    local.add_argument("--summary", type=Path, required=True)
    local.add_argument("--predictions", type=Path, required=True)
    args = parser.parse_args()
    manifest_path = args.output / "dataset_manifest.json"
    if args.command == "snapshot":
        manifest = snapshot_dataset()
        write_json(manifest_path, manifest)
        print(f"{len(manifest['tasks'])} tasks, {len(manifest['repositories'])} repositories; {manifest_path}")
        return
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if args.command == "public":
        report = download_public_scores(manifest)
        output = args.output / "published_baselines.json"
        if not report["scores"]:
            raise ValueError("No v1.0 public baseline scores could be cross-checked")
        print(f"Cross-checked {len(report['scores'])} published SusVibes summaries")
    else:
        report = import_project_result(args.summary, args.predictions, manifest)
        output = args.output / "project_scores" / f"{report['predictions_sha256']}-{report['summary_sha256']}.json"
    write_json(output, report)
    print(output)


if __name__ == "__main__":
    main()
