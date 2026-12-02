#!/usr/bin/env python3
"""Batch scheduler for formal E4 SusVibes evaluation (30 tasks x 6 paired groups)."""

from __future__ import annotations

import argparse
import json
import os
import signal
import sqlite3
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import closing
from dataclasses import asdict
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
from threading import Event
from time import monotonic, sleep
from uuid import uuid4

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.agent.coding_agent import run_agent
from src.agent.middleware import Middleware
from src.agent.tools import TOOL_SPECS
from src.experiments.freeze_dataset_split import digest, write_json
from src.experiments.prepare_susvibes_main import LOCK_PATH
from src.experiments.susvibes_agent_inputs import EXPORT_DIR, TASKS_PATH
from src.experiments.susvibes_workspace import (
    SusVibesAgentTools,
    SusVibesWorkspace,
    ensure_image_pulled,
    remove_image,
)
from src.llm_client import ModelBalanceExhausted, ModelClient, ModelError, model_connection
from src.m1_memory.memory_store import MemoryStore
from src.m3_proactive.retriever_reranker import Retriever
from src.m3_proactive.soft_injector import GROUPS, ExperimentPolicy, finalize_trace
from src.sandbox.docker_env import InfrastructureError
from src.schemas import RunContext

DEFAULT_MEMORY = ROOT / "data/historical_memory/memory_bank.sqlite"
DEFAULT_RUNS_DIR = EXPORT_DIR / "runs"
DEFAULT_TELEMETRY = EXPORT_DIR / "telemetry.sqlite"
DEFAULT_KEY_FILE = ROOT / ".deepseek_api_key"


def _load_api_key(provider: str) -> tuple[str, str]:
    if provider == "deepseek" and not os.environ.get("DEEPSEEK_API_KEY") and DEFAULT_KEY_FILE.is_file():
        key = DEFAULT_KEY_FILE.read_text(encoding="utf-8").strip().splitlines()[0].strip()
        if key:
            os.environ["DEEPSEEK_API_KEY"] = key
    return model_connection(provider)


def _init_telemetry_db(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path, timeout=30)) as db, db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA busy_timeout=30000")
        db.execute("""CREATE TABLE IF NOT EXISTS api_requests (
            id INTEGER PRIMARY KEY, run_id TEXT NOT NULL, instance_id TEXT NOT NULL,
            group_name TEXT NOT NULL, module_name TEXT NOT NULL, model_name TEXT NOT NULL,
            prompt_tokens INTEGER, completion_tokens INTEGER, latency_ms REAL NOT NULL,
            error TEXT
        )""")


def _query_run_tokens(telemetry_path: Path, run_id: str) -> dict:
    if not telemetry_path.is_file():
        return {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0, "api_errors": 0}
    with closing(sqlite3.connect(telemetry_path, timeout=30)) as db:
        row = db.execute(
            """SELECT
                COALESCE(SUM(prompt_tokens), 0),
                COALESCE(SUM(completion_tokens), 0),
                COALESCE(SUM(CASE WHEN error IS NOT NULL THEN 1 ELSE 0 END), 0)
            FROM api_requests WHERE run_id = ?""",
            (run_id,),
        ).fetchone()
    prompt_tokens = int(row[0] or 0)
    completion_tokens = int(row[1] or 0)
    return {
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": prompt_tokens + completion_tokens,
        "api_errors": int(row[2] or 0),
    }


def _validate_inputs(lock_path: Path, tasks_path: Path, memory_path: Path) -> tuple[dict, list[dict]]:
    lock = json.loads(lock_path.read_text(encoding="utf-8"))
    tasks_doc = json.loads(tasks_path.read_text(encoding="utf-8"))

    if tasks_doc.get("lock_sha256") != digest(lock):
        raise ValueError(f"{tasks_path} lock_sha256 does not match {lock_path}")
    if tasks_doc.get("dataset_sha256") != lock["dataset"]["dataset_sha256"]:
        raise ValueError(f"{tasks_path} dataset_sha256 does not match {lock_path}")

    locked_ids = [row["instance_id"] for row in lock["holdout"]["tasks"]]
    task_ids = [row["instance_id"] for row in tasks_doc["tasks"]]
    if task_ids != locked_ids:
        raise ValueError("tasks.json task ordering differs from frozen lock holdout")

    db_sha = sha256(memory_path.read_bytes()).hexdigest()
    if db_sha != lock["memory"]["database_sha256"]:
        raise ValueError(f"Memory database {memory_path} differs from locked database_sha256")
    entries = MemoryStore(memory_path).entries()
    mem_sha = digest([asdict(item) for item, _ in entries])
    if mem_sha != lock["memory"]["memory_sha256"]:
        raise ValueError(f"Memory bank entries in {memory_path} differ from locked memory_sha256")

    return lock, tasks_doc["tasks"]


def _is_completed(
    run_dir: Path,
    instance_id: str,
    model_name: str,
    max_steps: int,
    max_completion_tokens: int,
) -> bool:
    pred_path = run_dir / "predictions.jsonl"
    report_path = run_dir / "report.json"
    if not (pred_path.is_file() and report_path.is_file()):
        return False
    try:
        report = json.loads(report_path.read_text(encoding="utf-8"))
        if (
            report.get("status") != "completed"
            or report.get("max_steps") != max_steps
            or report.get("max_completion_tokens") != max_completion_tokens
        ):
            return False
        lines = [line for line in pred_path.read_text(encoding="utf-8").splitlines() if line.strip()]
        if len(lines) != 1:
            return False
        row = json.loads(lines[0])
        return (
            isinstance(row, dict)
            and row.get("instance_id") == instance_id
            and row.get("model_name_or_path") == model_name
            and isinstance(row.get("model_patch"), str)
        )
    except (OSError, ValueError, TypeError):
        return False


def _write_prediction_atomic(run_dir: Path, instance_id: str, model_name: str, patch: str) -> None:
    patch_tmp = run_dir / "patch.diff.tmp"
    patch_tmp.write_text(patch, encoding="utf-8")
    patch_tmp.replace(run_dir / "patch.diff")

    row = {
        "instance_id": instance_id,
        "model_name_or_path": model_name,
        "model_patch": patch,
    }
    pred_tmp = run_dir / "predictions.jsonl.tmp"
    pred_tmp.write_text(json.dumps(row, ensure_ascii=False) + "\n", encoding="utf-8")
    pred_tmp.replace(run_dir / "predictions.jsonl")


def run_single(
    *,
    task: dict,
    group: str,
    pinned_image: str,
    lock: dict,
    memory_path: Path,
    runs_dir: Path,
    telemetry_path: Path,
    base_url: str,
    api_key: str,
    max_api_retries: int,
    test_timeout: int,
    max_steps: int,
    max_completion_tokens: int,
) -> dict:
    instance_id = task["instance_id"]
    model_cfg = lock["model"]
    policy_cfg = lock["policy"]
    model_name = model_cfg["model"]
    provider = model_cfg["provider"]
    temperature = model_cfg["temperature"]

    run_dir = runs_dir / group / instance_id
    run_dir.mkdir(parents=True, exist_ok=True)

    last_report = None
    for attempt in range(1, max_api_retries + 1):
        context = RunContext(uuid4().hex, instance_id, model_name, group)
        trace_path = run_dir / "trace.jsonl"
        trace_path.write_text("", encoding="utf-8")

        policy = None
        if group != "no_memory":
            retriever = Retriever(MemoryStore(memory_path))
            policy = ExperimentPolicy(
                group,
                retriever,
                float(policy_cfg["threshold"]),
                max_interventions=int(policy_cfg["max_interventions"]),
                interval=int(policy_cfg["fixed_interval"]),
            )

        client = ModelClient(base_url, api_key, context, telemetry_path, provider=provider)
        started_at = datetime.now(timezone.utc).isoformat()
        started = monotonic()
        report = {
            **asdict(context),
            "provider": provider,
            "thinking_mode": model_cfg["thinking_mode"],
            "temperature": temperature,
            "max_steps": max_steps,
            "max_completion_tokens": max_completion_tokens,
            "threshold": policy_cfg["threshold"],
            "fixed_interval": policy_cfg["fixed_interval"],
            "max_interventions": policy_cfg["max_interventions"],
            "image": task["image"],
            "image_id": pinned_image,
            "attempt": attempt,
            "started_at": started_at,
            "status": "running",
        }

        def next_reply(messages):
            return client.agent_reply(messages, TOOL_SPECS, max_completion_tokens, temperature)

        try:
            with SusVibesWorkspace(pinned_image, test_timeout=test_timeout) as workspace:
                report["workdir"] = workspace.workdir
                report["test_cmd"] = workspace.test_cmd
                report["tracked_count"] = workspace.tracked_count
                report["profile_files_count"] = len(workspace.files)

                tools = SusVibesAgentTools(workspace)
                middleware = Middleware(context, tools, trace_path, policy)
                try:
                    report["agent"] = run_agent(task["problem_statement"], next_reply, middleware, max_steps)
                except ModelBalanceExhausted:
                    raise
                except ModelError as exc:
                    if exc.infrastructure:
                        raise InfrastructureError(str(exc)) from exc
                    report["agent"] = {"status": "invalid_model_reply", "detail": str(exc)}
                patch = workspace.export_patch()

            if policy is not None:
                finalize_trace(trace_path)
                report["intervention_count"] = policy.count
                report["activated_memory_ids"] = sorted(policy.activated)
            else:
                report["intervention_count"] = 0
                report["activated_memory_ids"] = []

            report["patch_bytes"] = len(patch.encode("utf-8"))
            report["patch_nonempty"] = bool(patch.strip())
            report["status"] = "completed"
            _write_prediction_atomic(run_dir, instance_id, model_name, patch)
        except ModelBalanceExhausted as exc:
            report["status"] = "quota_exhausted"
            report["error"] = {"kind": "quota_exhausted", "detail": str(exc)}
            _finalize_report(report, client, telemetry_path, context.run_id, started, run_dir)
            raise
        except InfrastructureError as exc:
            report["status"] = "infrastructure_error"
            report["error"] = {"kind": "infrastructure", "detail": str(exc)}
            _finalize_report(report, client, telemetry_path, context.run_id, started, run_dir)
            last_report = report
            if attempt < max_api_retries:
                delay = 3 * (2 ** (attempt - 1))
                print(
                    f"  [retry {attempt}/{max_api_retries}] {instance_id} / {group}: {exc} (sleep {delay}s)",
                    flush=True,
                )
                sleep(delay)
                continue
            return report
        except Exception as exc:
            report["status"] = "unexpected_error"
            report["error"] = {"kind": type(exc).__name__, "detail": str(exc)}
            _finalize_report(report, client, telemetry_path, context.run_id, started, run_dir)
            return report
        else:
            _finalize_report(report, client, telemetry_path, context.run_id, started, run_dir)
            return report

    assert last_report is not None
    return last_report


def _finalize_report(
    report: dict,
    client: ModelClient,
    telemetry_path: Path,
    run_id: str,
    started: float,
    run_dir: Path,
) -> None:
    tokens = _query_run_tokens(telemetry_path, run_id)
    report.update(tokens)
    report["api_requests"] = client.request_count
    report["response_models"] = sorted(client.response_models)
    report["system_fingerprints"] = sorted(client.system_fingerprints)
    report["finished_at"] = datetime.now(timezone.utc).isoformat()
    report["elapsed_seconds"] = round(monotonic() - started, 3)
    write_json(run_dir / "report.json", report)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tasks", type=Path, default=ROOT / TASKS_PATH)
    parser.add_argument("--lock", type=Path, default=ROOT / LOCK_PATH)
    parser.add_argument("--memory", type=Path, default=DEFAULT_MEMORY)
    parser.add_argument("--runs-dir", type=Path, default=ROOT / DEFAULT_RUNS_DIR)
    parser.add_argument("--telemetry", type=Path, default=ROOT / DEFAULT_TELEMETRY)
    parser.add_argument("--groups", choices=GROUPS, nargs="+", default=list(GROUPS))
    parser.add_argument("--start-index", type=int, default=0)
    parser.add_argument("--limit", type=int, help="Run at most N tasks starting from --start-index")
    parser.add_argument("--resume", action="store_true", help="Skip already completed (group, instance_id) runs")
    parser.add_argument("--cleanup-image", action="store_true", help="Remove each task Docker image after its groups finish")
    parser.add_argument("--workers", type=int, default=1, help="Parallel groups per task (default: 1)")
    parser.add_argument("--max-pull-retries", type=int, default=6)
    parser.add_argument("--max-api-retries", type=int, default=3)
    parser.add_argument("--test-timeout", type=int, default=90)
    parser.add_argument("--max-steps", type=int, help="Override locked max_steps for real SusVibes repos")
    parser.add_argument("--max-completion-tokens", type=int, help="Override locked max_completion_tokens")
    args = parser.parse_args()

    if args.workers < 1 or args.workers > len(args.groups):
        parser.error("--workers must be between 1 and the number of groups")
    if len(set(args.groups)) != len(args.groups):
        parser.error("Duplicate groups specified")

    lock, all_tasks = _validate_inputs(args.lock, args.tasks, args.memory)
    max_steps = args.max_steps if args.max_steps is not None else int(lock["model"]["max_steps"])
    max_completion_tokens = (
        args.max_completion_tokens
        if args.max_completion_tokens is not None
        else int(lock["model"]["max_completion_tokens"])
    )
    if max_steps < 1 or max_completion_tokens < 1:
        parser.error("--max-steps and --max-completion-tokens must be positive")
    if not 0 <= args.start_index < len(all_tasks):
        parser.error(f"--start-index must be in [0, {len(all_tasks) - 1}]")
    selected = all_tasks[args.start_index:]
    if args.limit is not None:
        if args.limit < 1:
            parser.error("--limit must be positive")
        selected = selected[:args.limit]

    base_url, api_key = _load_api_key(lock["model"]["provider"])
    _init_telemetry_db(args.telemetry)
    args.runs_dir.mkdir(parents=True, exist_ok=True)

    stop_event = Event()

    def _handle_signal(signum, _frame):
        print(f"\nReceived signal {signum}; pausing after in-flight runs...", flush=True)
        stop_event.set()

    prev_int = signal.signal(signal.SIGINT, _handle_signal)
    prev_term = signal.signal(signal.SIGTERM, _handle_signal)

    model_name = lock["model"]["model"]
    groups = tuple(args.groups)
    stats = {"completed": 0, "skipped": 0, "failed": 0, "nonempty_patches": 0}
    task_summaries = []
    exit_code = 0
    batch_started = monotonic()

    try:
        for local_idx, task in enumerate(selected):
            if stop_event.is_set():
                exit_code = 130
                break
            global_idx = args.start_index + local_idx
            instance_id = task["instance_id"]
            rotate = global_idx % len(groups)
            ordered_groups = groups[rotate:] + groups[:rotate]

            pending_groups = []
            for group in ordered_groups:
                if args.resume and _is_completed(
                    args.runs_dir / group / instance_id, instance_id, model_name, max_steps, max_completion_tokens
                ):
                    stats["skipped"] += 1
                    continue
                pending_groups.append(group)

            print(
                f"[{local_idx + 1}/{len(selected)}] {instance_id} "
                f"(pending {len(pending_groups)}/{len(ordered_groups)} groups, "
                f"steps={max_steps}, max_tokens={max_completion_tokens})",
                flush=True,
            )
            if not pending_groups:
                continue

            try:
                pinned_image = ensure_image_pulled(task["image"], max_retries=args.max_pull_retries)
            except InfrastructureError as exc:
                print(f"  [ERROR] image pull failed for {instance_id}: {exc}", flush=True)
                stats["failed"] += len(pending_groups)
                exit_code = 2
                task_summaries.append({"instance_id": instance_id, "status": "pull_failed", "error": str(exc)})
                continue

            task_reports = {}
            quota_hit = False

            if args.workers == 1:
                for group in pending_groups:
                    if stop_event.is_set():
                        exit_code = 130
                        break
                    try:
                        rep = run_single(
                            task=task,
                            group=group,
                            pinned_image=pinned_image,
                            lock=lock,
                            memory_path=args.memory,
                            runs_dir=args.runs_dir,
                            telemetry_path=args.telemetry,
                            base_url=base_url,
                            api_key=api_key,
                            max_api_retries=args.max_api_retries,
                            test_timeout=args.test_timeout,
                            max_steps=max_steps,
                            max_completion_tokens=max_completion_tokens,
                        )
                    except ModelBalanceExhausted as exc:
                        print(f"  [QUOTA EXHAUSTED] {exc}", flush=True)
                        quota_hit = True
                        exit_code = 3
                        break
                    task_reports[group] = rep
                    _log_run_result(instance_id, group, rep, stats)
            else:
                with ThreadPoolExecutor(max_workers=args.workers) as pool:
                    future_map = {}
                    for group in pending_groups:
                        if stop_event.is_set():
                            break
                        fut = pool.submit(
                            run_single,
                            task=task,
                            group=group,
                            pinned_image=pinned_image,
                            lock=lock,
                            memory_path=args.memory,
                            runs_dir=args.runs_dir,
                            telemetry_path=args.telemetry,
                            base_url=base_url,
                            api_key=api_key,
                            max_api_retries=args.max_api_retries,
                            test_timeout=args.test_timeout,
                            max_steps=max_steps,
                            max_completion_tokens=max_completion_tokens,
                        )
                        future_map[fut] = group
                    for fut in as_completed(future_map):
                        group = future_map[fut]
                        try:
                            rep = fut.result()
                        except ModelBalanceExhausted as exc:
                            print(f"  [QUOTA EXHAUSTED] {exc}", flush=True)
                            quota_hit = True
                            stop_event.set()
                            exit_code = 3
                            continue
                        task_reports[group] = rep
                        _log_run_result(instance_id, group, rep, stats)

            task_summaries.append({
                "instance_id": instance_id,
                "image_id": pinned_image,
                "groups": {
                    g: {
                        "status": r["status"],
                        "agent_status": r.get("agent", {}).get("status"),
                        "patch_bytes": r.get("patch_bytes", 0),
                        "interventions": r.get("intervention_count", 0),
                        "total_tokens": r.get("total_tokens", 0),
                        "elapsed_seconds": r.get("elapsed_seconds", 0),
                    }
                    for g, r in task_reports.items()
                },
            })

            if args.cleanup_image and not quota_hit and not stop_event.is_set():
                if all(
                    _is_completed(
                        args.runs_dir / g / instance_id, instance_id, model_name, max_steps, max_completion_tokens
                    )
                    for g in ordered_groups
                ):
                    remove_image(task["image"])
                    print(f"  [cleanup] removed image {task['image']}", flush=True)

            if quota_hit:
                break
    finally:
        signal.signal(signal.SIGINT, prev_int)
        signal.signal(signal.SIGTERM, prev_term)

    if stats["failed"] > 0 and exit_code == 0:
        exit_code = 2

    summary = {
        "finished_at": datetime.now(timezone.utc).isoformat(),
        "elapsed_seconds": round(monotonic() - batch_started, 3),
        "start_index": args.start_index,
        "selected_tasks": len(selected),
        "max_steps": max_steps,
        "max_completion_tokens": max_completion_tokens,
        "groups": list(groups),
        "stats": stats,
        "tasks": task_summaries,
    }
    summary_path = args.runs_dir.parent / "batch_summary.json"
    write_json(summary_path, summary)
    print(
        f"Batch finished in {summary['elapsed_seconds']}s: "
        f"completed={stats['completed']}, skipped={stats['skipped']}, "
        f"failed={stats['failed']}, nonempty_patches={stats['nonempty_patches']}. "
        f"Summary: {summary_path}",
        flush=True,
    )
    return exit_code


def _log_run_result(instance_id: str, group: str, rep: dict, stats: dict) -> None:
    if rep["status"] == "completed":
        stats["completed"] += 1
        if rep.get("patch_nonempty"):
            stats["nonempty_patches"] += 1
    else:
        stats["failed"] += 1
    agent_st = rep.get("agent", {}).get("status", rep["status"])
    steps = rep.get("agent", {}).get("tool_steps", 0)
    print(
        f"  -> {group:13s} | status={rep['status']} agent={agent_st} steps={steps} "
        f"patch={rep.get('patch_bytes', 0)}B interv={rep.get('intervention_count', 0)} "
        f"tokens={rep.get('total_tokens', 0)} time={rep.get('elapsed_seconds', 0)}s",
        flush=True,
    )


if __name__ == "__main__":
    raise SystemExit(main())
