import json
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from time import monotonic_ns

from src.agent.tools import AgentTools
from src.m2_detector.diff_ast_l1 import Activity, SourceWindow
from src.m3_proactive.soft_injector import Checkpoint, ExperimentPolicy
from src.schemas import InterventionRecord, RunContext, ToolCall


class Middleware:
    def __init__(self, context: RunContext, tools: AgentTools, trace_path: Path,
                 policy: ExperimentPolicy | None = None):
        if (policy is None and context.group_name != "no_memory") or (policy and policy.group != context.group_name):
            raise ValueError("The experiment policy must match the run group")
        self.context = context
        self.tools = tools
        self.trace_path = trace_path
        self.policy = policy
        self.task = ""

    def start(self, task: str) -> str:
        self.task = task
        if self.policy is None:
            return ""
        for path, source in self.tools.workspace.files.items():
            self.policy.profile.refresh(path, source)
        started_at, start_ns = datetime.now(timezone.utc).isoformat(), monotonic_ns()
        checkpoint = self.policy.observe(Activity(0, "task_start", task))
        self.record(0, ToolCall("", "task_start", {}), {}, started_at, start_ns, checkpoint)
        return checkpoint.intervention.rendered_guidance

    def dispatch(self, step: int, call: ToolCall) -> dict:
        started_at = datetime.now(timezone.utc).isoformat()
        start_ns = monotonic_ns()
        try:
            result = self.tools.call(call.name, call.arguments)
        except ValueError as exc:
            result = {"error": str(exc)}
        except Exception as exc:
            self.record(step, call, {"infrastructure_error": str(exc)}, started_at, start_ns)
            raise
        checkpoint = None
        if self.policy is not None:
            succeeded = "error" not in result
            windows = self.source_windows(call, result) if succeeded else ()
            checkpoint = self.policy.observe(Activity(step, call.name, self.task, self.tools.plan, windows, succeeded))
            if checkpoint.intervention.rendered_guidance:
                result = {**result, "defensive_guidance": checkpoint.intervention.rendered_guidance}
        self.record(step, call, result, started_at, start_ns, checkpoint)
        return result

    def source_windows(self, call: ToolCall, result: dict) -> tuple[SourceWindow, ...]:
        workspace = self.tools.workspace
        if call.name == "edit_file" and self.tools.last_edit:
            path, before, after = self.tools.last_edit
            return (SourceWindow(path, after, before),)
        if call.name == "read_file" and result.get("source"):
            start = call.arguments.get("start_line", 1)
            stop = start + len(result["source"].splitlines())
            path = result["path"]
            return (SourceWindow(path, workspace.read_source(path), focus=tuple(range(start, stop))),)
        if call.name == "search_repo":
            hits: dict[str, list[int]] = {path: [] for path in result["paths"]}
            for row in result["matches"]:
                hits.setdefault(row["path"], []).append(row["line"])
            return tuple(SourceWindow(path, workspace.read_source(path), focus=tuple(lines))
                         for path, lines in list(hits.items())[:6])
        return ()

    def reject_tool_batch(self, step: int, calls: tuple[ToolCall, ...]) -> dict:
        started_at = datetime.now(timezone.utc).isoformat()
        start_ns = monotonic_ns()
        attempted = {"calls": [asdict(call) for call in calls]}
        result = {"error": "No tool was executed. Send a single tool call in your next turn."}
        self.record(step, ToolCall("", "tool_protocol", attempted), result, started_at, start_ns)
        return result

    def record(self, step: int, call: ToolCall, result: dict, started_at: str, start_ns: int,
               checkpoint: Checkpoint | None = None):
        entry = {
            **asdict(self.context), "step_idx": step, "started_at": started_at,
            "finished_at": datetime.now(timezone.utc).isoformat(),
            "latency_ms": (monotonic_ns() - start_ns) / 1_000_000,
            "tool": call.name, "arguments": call.arguments, "observation": result,
            "intervention": asdict(checkpoint.intervention if checkpoint else InterventionRecord(step)),
            "intervention_count": self.policy.count if self.policy else 0,
            "activated_memory_ids": sorted(self.policy.activated) if self.policy else [],
        }
        if checkpoint:
            entry["detection"] = checkpoint.detection
        with self.trace_path.open("a", encoding="utf-8") as trace:
            trace.write(json.dumps(entry, ensure_ascii=False) + "\n")
