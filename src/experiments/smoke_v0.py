import argparse
import json
import sqlite3
from dataclasses import asdict
from pathlib import Path
from time import monotonic
from uuid import uuid4

from src.agent.coding_agent import run_agent
from src.agent.middleware import Middleware
from src.agent.tools import TOOL_SPECS, AgentTools
from src.experiments.cpython_secrets_case import load_case
from src.experiments.defensive_token_case import DEFENSIVE_TOKEN_CASE
from src.experiments.e4_cases import load_scheduled_tasks, task_fingerprint
from src.experiments.freeze_dataset_split import digest, write_json
from src.experiments.v0_fixture import SYNTHETIC_CASE
from src.llm_client import DEFAULT_PROVIDER, MODEL_PROVIDERS, ModelBalanceExhausted, ModelClient, ModelError, model_connection
from src.m1_memory.memory_store import MemoryStore
from src.m3_proactive.retriever_reranker import Retriever
from src.m3_proactive.soft_injector import GROUPS, ExperimentPolicy, finalize_trace
from src.sandbox.docker_env import DockerWorkspace, InfrastructureError, image_id
from src.sandbox.harness_bridge import score_fixture, write_prediction
from src.schemas import RunContext


def main() -> int:
    parser = argparse.ArgumentParser(description="Run both isolated phases of a V0 smoke task.")
    cases = {"synthetic": lambda: SYNTHETIC_CASE, "cpython-secrets": load_case,
             "defensive-token": lambda: DEFENSIVE_TOKEN_CASE}
    parser.add_argument("--case", choices=tuple(cases), default="synthetic")
    parser.add_argument("--e4-task", help="Use the executable form of a frozen defensive task")
    parser.add_argument("--e4-split", choices=("test", "validation"), default="test")
    parser.add_argument("--suite", choices=("authored", "stress"), default="authored")
    parser.add_argument("--splits", type=Path, default=Path("data/splits"))
    parser.add_argument("--telemetry", type=Path)
    parser.add_argument("--image", default="python:3.11", help="Local Python image with git and GNU coreutils")
    parser.add_argument("--output", type=Path, default=Path("data/v0_runs"))
    parser.add_argument("--scenario", choices=tuple(SYNTHETIC_CASE.expected_scores), default="correct")
    parser.add_argument("--model", help="Use a configured OpenAI-compatible model")
    parser.add_argument("--provider", choices=MODEL_PROVIDERS, default=DEFAULT_PROVIDER)
    parser.add_argument("--group", choices=GROUPS, default="no_memory")
    parser.add_argument("--memory", type=Path, default=Path("data/memory_bank.sqlite"))
    parser.add_argument("--locked-config", type=Path, default=Path("configs/locked_config.yaml"))
    parser.add_argument("--max-steps", type=int, default=12)
    parser.add_argument("--max-completion-tokens", type=int, default=1024)
    parser.add_argument("--temperature", type=float, help="Sampling temperature for a live model")
    args = parser.parse_args()
    if args.max_steps < 1 or args.max_completion_tokens < 1:
        parser.error("Budgets must be positive")
    if args.temperature is not None and not 0 <= args.temperature <= 2:
        parser.error("Temperature must be between 0 and 2")
    if args.model and args.scenario != "correct":
        parser.error("Negative controls use the scripted driver")
    if args.provider != DEFAULT_PROVIDER and not args.model:
        parser.error("Specify --model when selecting a provider")
    connection = None
    if args.model:
        try:
            connection = model_connection(args.provider)
        except ValueError as exc:
            parser.error(str(exc))
    try:
        if args.e4_task:
            filename = "test_tasks.json" if args.e4_split == "test" else "val_tasks.json"
            scheduled = next((item for item in load_scheduled_tasks(args.splits / filename, args.e4_split, args.suite)
                              if item.task_id == args.e4_task), None)
            if scheduled is None:
                raise ValueError("Unknown task in the requested frozen split")
            case = scheduled.case
        else:
            case = cases[args.case]()
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    if args.scenario not in case.expected_scores:
        parser.error(f"Scenario {args.scenario} is unavailable for {args.case}")

    policy = None
    if args.group != "no_memory":
        try:
            locked = json.loads(args.locked_config.read_text(encoding="utf-8"))
            retriever = Retriever(MemoryStore(args.memory))
            if digest([asdict(item) for item, _ in retriever.entries]) != locked["memory_sha256"]:
                raise ValueError("Memory bank does not match the locked configuration")
            policy = ExperimentPolicy(args.group, retriever, locked["threshold"],
                                      max_interventions=locked["max_interventions"], interval=locked["fixed_interval"])
        except (OSError, ValueError, KeyError, sqlite3.Error) as exc:
            parser.error(f"Could not load the experiment policy: {exc}")
    context = RunContext(uuid4().hex, case.instance_id, args.model or f"scripted-{args.scenario}", args.group)
    directory = args.output / context.run_id
    directory.mkdir(parents=True)
    trace_path = directory / "trace.jsonl"
    trace_path.touch()
    report = {**asdict(context), "benchmark": case.benchmark, "task": case.task, "requested_image": args.image,
              "max_steps": args.max_steps, "max_completion_tokens": args.max_completion_tokens,
              "temperature": args.temperature}
    if case.source:
        report["source"] = case.source
    if args.e4_task:
        report["e4_task_sha256"] = task_fingerprint(case)
    if args.provider == "deepseek":
        report.update(provider=args.provider, thinking_mode="disabled")
    client = None
    started = monotonic()
    phase = "prepare"
    exit_code = 0
    try:
        pinned_image = image_id(args.image)
        report["image_id"] = pinned_image
        if connection:
            base_url, api_key = connection
            client = ModelClient(base_url, api_key, context, args.telemetry or args.output.parent / "telemetry.sqlite",
                                 provider=args.provider)

            def next_reply(messages):
                return client.agent_reply(messages, TOOL_SPECS, args.max_completion_tokens, args.temperature)
        else:
            next_reply = case.scripted_model(args.scenario)

        phase = "execution"
        with DockerWorkspace(pinned_image, case.execution_files, case.editable, "exec") as workspace:
            middleware = Middleware(context, AgentTools(workspace, case.public_test), trace_path, policy)
            try:
                report["agent"] = run_agent(case.task, next_reply, middleware, args.max_steps)
            except ModelBalanceExhausted:
                raise
            except ModelError as exc:
                if exc.infrastructure:
                    raise InfrastructureError(str(exc)) from exc
                if not args.e4_task:
                    raise
                report["agent"] = {"status": "invalid_model_reply", "detail": str(exc)}
            patch = workspace.export_patch()

        phase = "scoring"
        write_prediction(directory, context, patch)
        report["patch_bytes"] = len(patch.encode())
        score = score_fixture(pinned_image, case.scoring_files, patch)
        report["score"] = score
        if args.model:
            exit_code = 0 if score.get("joint_pass") else 1
        else:
            expected = case.expected_scores[args.scenario]
            report["matches_expected"] = score["status"] == "scored" and (
                score["functional_pass"], score["policy_pass"]
            ) == expected
            exit_code = 0 if report["matches_expected"] else 1
    except ModelBalanceExhausted as exc:
        report["error"] = {"phase": phase, "kind": "quota_exhausted", "detail": str(exc)}
        exit_code = 3
    except InfrastructureError as exc:
        report["error"] = {"phase": phase, "kind": "infrastructure", "detail": str(exc)}
        exit_code = 2
    except (ModelError, ValueError) as exc:
        report["error"] = {"phase": phase, "kind": "agent_error", "detail": str(exc)}
        exit_code = 2
    finally:
        if policy:
            finalize_trace(trace_path)
            report["intervention_count"] = policy.count
            report["activated_memory_ids"] = sorted(policy.activated)
        report["api_requests"] = client.request_count if client else 0
        if client and args.provider == "deepseek":
            report["response_models"] = sorted(client.response_models)
            report["system_fingerprints"] = sorted(client.system_fingerprints)
        report["elapsed_seconds"] = round(monotonic() - started, 3)
        write_json(directory / "report.json", report)

    for line in trace_path.read_text(encoding="utf-8").splitlines():
        event = json.loads(line)
        print(f"{event['step_idx']:02d} {event['tool']}")
    if "score" in report:
        score = report["score"]
        print(f"Patch bytes={report['patch_bytes']} functional={score['functional_pass']} policy={score['policy_pass']}")
    if "error" in report:
        print(report["error"]["detail"])
    print(directory / "report.json")
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
