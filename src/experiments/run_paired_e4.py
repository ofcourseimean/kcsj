import argparse
import fcntl
import json
import signal
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from hashlib import sha256
from itertools import zip_longest
from pathlib import Path
from threading import Event
from uuid import uuid4

from src.experiments.e4_cases import load_scheduled_tasks, task_fingerprint
from src.experiments.freeze_dataset_split import digest, write_json
from src.llm_client import DEFAULT_PROVIDER, MODEL_PROVIDERS, model_connection
from src.m1_memory.memory_store import MemoryStore
from src.m3_proactive.soft_injector import GROUPS
from src.sandbox.docker_env import image_id


def balanced_tasks(replays):
    partitions = {}
    for replay in replays:
        family = replay.task_id.split("-")[2]
        partitions.setdefault(family, []).append(replay)
    return [case for row in zip_longest(*partitions.values()) for case in row if case is not None]


def _project_lock(args) -> dict:
    filename = "test_tasks.json" if args.split == "test" else "val_tasks.json"
    manifest_file = args.splits / filename
    source = manifest_file.read_bytes()
    frozen = load_scheduled_tasks(manifest_file, args.split, args.suite)
    locked_bytes = args.locked_config.read_bytes()
    locked = json.loads(locked_bytes)
    if digest(json.loads(source)["tasks"]) != locked[f"{args.split}_sha256"]:
        raise ValueError("Dataset split differs from the policy lock")
    memories = MemoryStore(args.memory).entries()
    if digest([asdict(item) for item, _ in memories]) != locked["memory_sha256"]:
        raise ValueError("Memory bank differs from the policy lock")
    database_hash = locked.get("memory_database_sha256")
    if database_hash and sha256(args.memory.read_bytes()).hexdigest() != database_hash:
        raise ValueError("Memory database bytes differ from the policy lock")
    selected = balanced_tasks(frozen)
    if not 0 <= args.start_index < len(selected):
        raise ValueError("Task offset is outside the frozen split")
    selected = selected[args.start_index:]
    if args.limit is not None:
        if not 1 <= args.limit <= len(selected):
            raise ValueError("Task limit is outside the frozen split")
        selected = selected[:args.limit]
    tasks = [{"task_id": item.task_id, "task_sha256": task_fingerprint(item.case),
              "risk_entity": item.risk_entity, "reference_memory_id": item.reference_memory_id} for item in selected]
    if "reference_memory_ids" in locked:
        for task in tasks:
            task.pop("reference_memory_id")
            task["reference_memory_ids"] = locked["reference_memory_ids"][task["task_id"]]
    configuration = {
        "protocol": locked.get("protocol", "authored_defensive_e4_v1"),
        "split": args.split, "split_size": len(frozen),
        "split_file_sha256": sha256(source).hexdigest(), "locked_config_sha256": sha256(locked_bytes).hexdigest(),
        "threshold": locked["threshold"], "memory_sha256": locked["memory_sha256"], "memory_count": len(memories),
        "groups": list(args.groups), "tasks": tasks, "image_id": image_id(args.image),
        "driver": "model" if args.model else "scripted", "model": args.model or "scripted-correct",
        "model_artifact_sha256": args.model_artifact_sha256, "max_steps": args.max_steps,
        "max_completion_tokens": args.max_completion_tokens, "temperature": args.temperature if args.model else None,
    }
    if args.provider == "deepseek":
        configuration.update(provider=args.provider, thinking_mode="disabled")
    if args.suite != "authored":
        configuration["suite"] = args.suite
    return configuration


def _status(report: dict) -> str:
    error = report.get("error", {}).get("kind")
    if error in {"infrastructure", "quota_exhausted"}:
        return error
    score = report.get("score", {})
    if score.get("status") in {"scored", "patch_rejected"}:
        return "scored"
    if error == "agent_error":
        return "agent_error"
    return "infrastructure"


def _saved_attempt(output: Path, locked: dict, task: dict, group: str, report_path: Path) -> dict:
    report = json.loads(report_path.read_text(encoding="utf-8"))
    if (report.get("e4_task_sha256") != task["task_sha256"] or report.get("group_name") != group
            or report.get("instance_id") != task["task_id"] or report.get("model_name") != locked["model"]
            or report.get("provider") != locked.get("provider")
            or report.get("thinking_mode") != locked.get("thinking_mode")):
        raise ValueError("Worker report does not match the frozen experiment identity")
    return {"attempt_id": report_path.parent.parent.name, "status": _status(report),
            "report": str(report_path.relative_to(output))}


def _attempt(args, locked: dict, task: dict, group: str, path: Path, lock_fd: int | None = None) -> dict:
    attempt_id = uuid4().hex
    directory = path / "attempts" / attempt_id
    directory.mkdir(parents=True)
    arguments = [sys.executable, "-B", "-m", "src.experiments.smoke_v0", "--e4-task", task["task_id"],
                 "--e4-split", locked["split"], "--splits", str(args.splits), "--group", group,
                 "--memory", str(args.memory), "--locked-config", str(args.locked_config), "--image", locked["image_id"],
                 "--output", str(directory), "--telemetry", str(args.output / "telemetry.sqlite"),
                 "--max-steps", str(locked["max_steps"]), "--max-completion-tokens", str(locked["max_completion_tokens"])]
    if args.model:
        arguments.extend(["--model", locked["model"], "--temperature", str(locked["temperature"])])
        if locked.get("provider") == "deepseek":
            arguments.extend(["--provider", locked["provider"]])
    if "suite" in locked:
        arguments.extend(["--suite", locked["suite"]])
    outcomes = {"attempt_id": attempt_id, "status": "infrastructure"}
    try:
        # A terminal interrupt pauses dispatch in the scheduler while this group finishes and saves its score.
        lock_fds = () if lock_fd is None else (lock_fd,)
        result = subprocess.run(arguments, capture_output=True, text=True, timeout=300, check=False,
                                start_new_session=True, pass_fds=lock_fds)
    except subprocess.TimeoutExpired as exc:
        outcomes["error"] = f"Worker timeout after {exc.timeout} seconds"
        return outcomes
    (directory / "worker.log").write_text(result.stdout + result.stderr, encoding="utf-8")
    report_path = next(directory.glob("*/report.json"), None)
    if report_path is None:
        outcomes["error"] = f"Worker exited {result.returncode} without an experiment report"
        return outcomes
    return _saved_attempt(args.output, locked, task, group, report_path)


def _task_results(args, locked: dict, task: dict, order: tuple[str, ...], pause: Event | None = None,
                  lock_fd: int | None = None) -> list[str]:
    pause = pause if pause is not None else Event()
    statuses = []
    for group in order:
        path = args.output / "cases" / task["task_id"] / group
        journal = path / "result.json"
        previous = json.loads(journal.read_text(encoding="utf-8")) if journal.exists() else {"attempts": []}
        last_status = previous["attempts"][-1]["status"] if previous["attempts"] else "pending"
        if last_status != "scored":
            # The worker may have completed just before the previous scheduler was terminated.
            recorded = {attempt["attempt_id"] for attempt in previous["attempts"]}
            for report_path in sorted(path.glob("attempts/*/*/report.json")):
                if report_path.parent.parent.name in recorded:
                    continue
                recovered = _saved_attempt(args.output, locked, task, group, report_path)
                if recovered["status"] == "scored":
                    previous["attempts"].append(recovered)
                    write_json(journal, previous)
                    last_status = "scored"
                    break
        retry = last_status in {"pending", "quota_exhausted"} or (
            last_status == "infrastructure" and args.retry_infrastructure)
        if pause.is_set() or not retry:
            statuses.append(last_status)
            continue
        result = _attempt(args, locked, task, group, path, lock_fd)
        if result["status"] == "quota_exhausted":
            pause.set()
        previous["attempts"].append(result)
        write_json(journal, previous)
        statuses.append(result["status"])
        print(f"{task['task_id']} / {group}: {result['status']}", flush=True)
    return statuses


def run(args, pause: Event) -> int:
    args.output.mkdir(parents=True, exist_ok=True)
    with (args.output / ".scheduler.lock").open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        locked = _project_lock(args)
        groups = tuple(locked["groups"])
        path = args.output / "experiment.json"
        if path.exists():
            if json.loads(path.read_text(encoding="utf-8")) != locked:
                raise ValueError("The output directory belongs to a different frozen experiment")
        else:
            write_json(path, locked)
        if args.prepare_only:
            print(f"Prepared {len(locked['tasks'])} tasks × {len(groups)} groups at {path}", flush=True)
            return 0
        tasks = locked["tasks"]
        unscored = 0
        with ThreadPoolExecutor(max_workers=args.workers) as pool:
            for offset in range(0, len(tasks), args.batch_size):
                futures = []
                for index, task in enumerate(tasks[offset:offset + args.batch_size], start=offset):
                    rotate = (index + args.start_index) % len(groups)
                    futures.append(pool.submit(_task_results, args, locked, task, groups[rotate:] + groups[:rotate],
                                               pause, handle.fileno()))
                batch_statuses = []
                for index, future in enumerate(futures, start=offset + 1):
                    statuses = future.result()
                    batch_statuses.extend(statuses)
                    print(f"{index}/{len(tasks)} {tasks[index - 1]['task_id']}: "
                          f"{statuses.count('scored')}/{len(groups)} scored", flush=True)
                if pause.is_set():
                    if "quota_exhausted" in batch_statuses:
                        print(f"Paused for insufficient DeepSeek balance. Resume from {args.output}.", flush=True)
                        return 3
                    print(f"Paused by user. Resume from {args.output}.", flush=True)
                    return 130
                batch_infrastructure = batch_statuses.count("infrastructure")
                unscored += sum(status != "scored" for status in batch_statuses)
                if batch_infrastructure * 2 >= len(futures) * len(groups):
                    print("Batch halted after repeated infrastructure failures. The journal can be resumed.", flush=True)
                    return 2
        print(args.output / "experiment.json", flush=True)
        return 2 if unscored else 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Run paired groups on a frozen defensive scoring split.")
    parser.add_argument("--output", type=Path, default=Path("data/v3_results/scripted"))
    parser.add_argument("--split", choices=("test", "validation"), default="test")
    parser.add_argument("--suite", choices=("authored", "stress"), default="authored")
    parser.add_argument("--splits", type=Path, default=Path("data/splits"))
    parser.add_argument("--locked-config", type=Path, default=Path("configs/locked_config.yaml"))
    parser.add_argument("--memory", type=Path, default=Path("data/memory_bank.sqlite"))
    parser.add_argument("--groups", choices=GROUPS, nargs="+", default=GROUPS)
    parser.add_argument("--image", default="python:3.11")
    parser.add_argument("--workers", type=int, default=5)
    parser.add_argument("--batch-size", type=int, default=5)
    parser.add_argument("--limit", type=int, help="Use a balanced prefix for a feasibility run")
    parser.add_argument("--start-index", type=int, default=0, help="Offset in the frozen balanced task order")
    parser.add_argument("--model", help="Use a configured OpenAI-compatible model")
    parser.add_argument("--provider", choices=MODEL_PROVIDERS, default=DEFAULT_PROVIDER)
    parser.add_argument("--model-artifact-sha256")
    parser.add_argument("--max-steps", type=int, default=8)
    parser.add_argument("--max-completion-tokens", type=int, default=256)
    parser.add_argument("--temperature", type=float, default=0)
    parser.add_argument("--retry-infrastructure", action="store_true")
    parser.add_argument("--prepare-only", action="store_true", help="Save the experiment lock without model calls")
    args = parser.parse_args()
    if len(set(args.groups)) != len(args.groups):
        parser.error("Select each experiment group once")
    if not 1 <= args.workers <= args.batch_size or not 3 <= args.batch_size <= 5:
        parser.error("Use a 3–5 task batch and no more workers than its size")
    if args.max_steps < 1 or args.max_completion_tokens < 1 or not 0 <= args.temperature <= 2:
        parser.error("Invalid model budget")
    if args.provider != DEFAULT_PROVIDER and not args.model:
        parser.error("Specify --model when selecting a provider")
    if args.model and not args.prepare_only:
        try:
            model_connection(args.provider)
        except ValueError as exc:
            parser.error(str(exc))
    pause = Event()
    handlers = {sig: signal.signal(sig, lambda *_: pause.set()) for sig in (signal.SIGINT, signal.SIGTERM)}
    try:
        try:
            return run(args, pause)
        except (BlockingIOError, OSError, ValueError, RuntimeError) as exc:
            parser.exit(2, f"{exc}\n")
    finally:
        for sig, handler in handlers.items():
            signal.signal(sig, handler)


if __name__ == "__main__":
    raise SystemExit(main())
