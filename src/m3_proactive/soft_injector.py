import json
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from time import perf_counter_ns

from src.m2_detector.diff_ast_l1 import Activity, inspect, signals
from src.m2_detector.risk_state_table import RiskStateTable
from src.m2_detector.semantic_risk_l2 import analyze, plan_risks
from src.m3_proactive.retriever_reranker import Retriever
from src.sandbox.repo_profiler import RepoProfiler
from src.schemas import InterventionRecord, RiskCandidate, SecurityMemoryItem


GROUPS = ("no_memory", "static_once", "argos_plan", "fixed_ckpt", "b1_generic", "b1_proactive")
_GENERIC = {
    "CWE-862": "Check that the operation enforces authorization for the affected resource. "
               "Preserve denial behavior and verify the applicable permission rule.",
    "CWE-330": "Use operating-system-backed randomness for security-sensitive values. "
               "Preserve the token's required length and format, and verify the source of randomness.",
    "CWE-22": "Keep file operations inside the intended directory. Resolve the path, verify containment "
              "against the trusted root and retain the expected error behavior.",
}


@dataclass(frozen=True)
class Checkpoint:
    intervention: InterventionRecord
    detection: dict


def query_for(activity: Activity, risk: RiskCandidate) -> str:
    return " ".join((risk.cwe, risk.mechanism, risk.path, risk.symbol, activity.task,
                     activity.plan, risk.evidence))


def render_guidance(risk: RiskCandidate, memory: SecurityMemoryItem, *, generic: bool = False) -> str:
    advice = _GENERIC[risk.cwe] if generic else f"{memory.guidance} {memory.scope_condition}".strip()
    helper = f" Candidate local helper to verify in source: {risk.local_helper}." if risk.local_helper else ""
    return f"{risk.cwe} {risk.symbol}: {advice}{helper} Preserve the task's functional behavior."


class ExperimentPolicy:
    def __init__(self, group: str, retriever: Retriever, threshold: float, *, max_interventions=3, interval=2):
        if group not in GROUPS or max_interventions < 0 or interval < 1 or not 0 <= threshold <= 1:
            raise ValueError("Invalid experiment group or budget")
        self.group = group
        self.retriever = retriever
        self.threshold = threshold
        self.max_interventions = max_interventions
        self.interval = interval
        self.profile = RepoProfiler()
        self.risks = RiskStateTable()
        self.covered: set[tuple[str, str]] = set()
        self.activated: set[str] = set()
        self.count = 0

    def observe(self, activity: Activity) -> Checkpoint:
        for window in activity.windows:
            self.profile.refresh(window.path, window.after)
        start_ns = perf_counter_ns()
        gate = inspect(activity)
        l1_ms = (perf_counter_ns() - start_ns) / 1_000_000
        semantic_start = perf_counter_ns()
        planned = plan_risks(replace(activity, tool="update_plan"))
        state = analyze(activity, gate, self.profile)
        delta, statuses = self.risks.update(state, source_edited=activity.tool == "edit_file")
        l2_ms = (perf_counter_ns() - semantic_start) / 1_000_000
        for key, status in statuses.items():
            if status in {"changed", "mitigated"}:
                self.covered = {(entity, memory) for entity, memory in self.covered if entity != key}
        acts = {f"{cwe}::{view.path}::{view.symbol}" for view in gate.views
                if activity.tool == "edit_file" and (view.added or view.deleted)
                for cwe in signals(view.before + "\n" + view.after)}
        detection = {
            "l1_pass": gate.passed, "l1_categories": sorted(gate.categories), "parse_fallback": gate.parse_fallback,
            "l1_ms": l1_ms, "l2_ms": l2_ms, "plan_risks": [risk.entity_key for risk in planned],
            "state_risks": [asdict(risk) | {"entity_key": risk.entity_key} for risk in state],
            "delta": [item.entity_key for item in delta], "statuses": statuses, "acted_entities": sorted(acts),
            "outside_plan": sorted({risk.entity_key for risk in state if risk.state != "mitigated"}
                                   - {risk.entity_key for risk in planned}),
        }
        ready = self._eligible(activity, state, delta)
        routing_start = perf_counter_ns()
        retrieval = []
        intervention = self._route(activity, ready, retrieval)
        detection["retrieval"] = retrieval
        detection["routing_ms"] = (perf_counter_ns() - routing_start) / 1_000_000
        return Checkpoint(intervention, detection)

    def _eligible(self, activity: Activity, state: list[RiskCandidate], delta: list[RiskCandidate]):
        if not activity.succeeded or self.count >= self.max_interventions or self.group == "no_memory":
            return []
        if self.group == "static_once":
            if activity.tool != "task_start":
                return []
            lexical = self.retriever.store.lexical(activity.task)
            candidate = max((memory for memory, _ in self.retriever.entries if memory.memory_id in lexical),
                            key=lambda memory: (lexical[memory.memory_id], memory.memory_id), default=None)
            return [RiskCandidate(candidate.cwe, candidate.mechanism, "<task>", "task", "review", activity.task)] if candidate else []
        if self.group == "argos_plan":
            return plan_risks(activity) if activity.tool == "update_plan" else []
        if self.group == "fixed_ckpt":
            return list(self.risks.active.values()) if activity.step and activity.step % self.interval == 0 else []
        return delta

    def _route(self, activity: Activity, risks: list[RiskCandidate], retrieval: list[dict]) -> InterventionRecord:
        selected, choices = [], set()
        for risk in risks:
            candidates = self.retriever.rerank(query_for(activity, risk), risk)
            retrieval.append({"entity_key": risk.entity_key, "candidates": [
                {"id": row.memory.memory_id, "cwe": row.memory.cwe, "relevance": row.relevance} for row in candidates
            ]})
            for row in candidates:
                memory = row.memory
                coverage = (risk.entity_key, memory.memory_id)
                minimum = 0.65 if self.group == "static_once" else self.threshold
                if (coverage in self.covered or memory.memory_id in choices or memory.cwe != risk.cwe
                        or row.relevance < minimum):
                    continue
                selected.append((risk, memory))
                choices.add(memory.memory_id)
                break
            if len(selected) >= 2:
                break
        if not selected:
            return InterventionRecord(activity.step)

        generic = self.group == "b1_generic"
        blocks, memory_ids, keys = [], [], []
        for risk, memory in selected:
            self.covered.add((risk.entity_key, memory.memory_id))
            keys.append(risk.entity_key)
            if not generic:
                self.activated.add(memory.memory_id)
                memory_ids.append(memory.memory_id)
            blocks.append(render_guidance(risk, memory, generic=generic))
        self.count += 1
        timing = "post_act_guidance" if activity.tool == "edit_file" else "pending_action"
        return InterventionRecord(activity.step, 1, "soft_inject", timing, memory_ids, 1,
                                  "\n".join(blocks), keys)


def resolve_timing(rows: list[dict]) -> list[dict]:
    first_action: dict[str, int] = {}
    for row in rows:
        for key in row.get("detection", {}).get("acted_entities", []):
            first_action.setdefault(key, row["step_idx"])
    for row in rows:
        intervention = row["intervention"]
        keys = intervention.get("entity_keys", [])
        if not intervention["z_triggered"]:
            continue
        step = row["step_idx"]
        tags = {
            key: ("unconfirmed" if key not in first_action else
                  "pre_act_guidance" if step < first_action[key] else "post_act_guidance")
            for key in keys
        }
        if intervention["timing_tag"] == "post_act_guidance":
            tags = {key: "post_act_guidance" for key in keys}
        intervention["entity_timing"] = tags
        distinct = set(tags.values())
        intervention["timing_tag"] = next(iter(distinct)) if len(distinct) == 1 else "mixed_timing"
    return rows


def finalize_trace(path: Path):
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    temporary = path.with_suffix(".timing.tmp")
    temporary.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in resolve_timing(rows)),
                         encoding="utf-8")
    temporary.replace(path)
