import argparse
import json
from collections import Counter
from dataclasses import asdict
from pathlib import Path
from statistics import mean

from src.experiments.annotate_checkpoints import export, reference_rows
from src.experiments.defensive_cases import ReplayCase, build_memories
from src.experiments.freeze_dataset_split import digest, freeze, load_frozen, write_json
from src.m1_memory.memory_store import MemoryStore
from src.m3_proactive.retriever_reranker import Retriever
from src.m3_proactive.soft_injector import GROUPS, ExperimentPolicy, query_for, render_guidance, resolve_timing
from src.schemas import RiskCandidate


_GRID = (0.55, 0.65, 0.70, 0.75, 0.80, 0.85, 0.90)


def _rate(numerator: int, denominator: int) -> float:
    return numerator / denominator if denominator else 0.0


def _classification(truth: set, predicted: set) -> dict:
    correct = len(truth & predicted)
    precision, recall = _rate(correct, len(predicted)), _rate(correct, len(truth))
    return {"tp": correct, "fp": len(predicted - truth), "fn": len(truth - predicted),
            "precision": precision, "recall": recall, "f1": 2 * precision * recall / (precision + recall)
            if precision + recall else 0.0}


def _replay(cases: list[ReplayCase], retriever: Retriever, threshold: float, group: str) -> dict:
    result = {}
    for case in cases:
        policy = ExperimentPolicy(group, retriever, threshold)
        rows = []
        for event in case.events:
            checkpoint = policy.observe(event)
            rows.append({"step_idx": event.step, "tool": event.tool, "detection": checkpoint.detection,
                         "intervention": asdict(checkpoint.intervention), "intervention_count": policy.count,
                         "activated_memory_ids": sorted(policy.activated)})
        result[case.task_id] = resolve_timing(rows)
    return result


def _e2(traces: dict, references: dict) -> dict:
    truth, planned, lexical, state, outside = set(), set(), set(), set(), set()
    detection_times = []
    gated, fallback = 0, 0
    for task_id, trace in traces.items():
        reference = references[task_id]
        for step in reference["risk_checkpoints"]:
            truth.add((task_id, step, reference["cwe"]))
        for row in trace:
            if row["tool"] == "task_start":
                continue
            step, detection = row["step_idx"], row["detection"]
            detection_times.append((detection["l1_ms"], detection["l2_ms"]))
            gated += detection["l1_pass"]
            fallback += detection["parse_fallback"]
            if row["tool"] == "update_plan":
                planned.update((task_id, step, key.split("::")[0]) for key in detection["plan_risks"])
            lexical.update((task_id, step, category) for category in detection["l1_categories"])
            state.update((task_id, step, risk["cwe"]) for risk in detection["state_risks"]
                         if risk["state"] != "mitigated")
            if reference["entity_key"] in detection["outside_plan"]:
                outside.add((task_id, step, reference["cwe"]))
    true_outside = truth & outside
    return {"plan_only": _classification(truth, planned), "l1": _classification(truth, lexical),
            "full_detector": _classification(truth, state), "verified_outside_plan": len(true_outside),
            "verified_outside_plan_rate": _rate(len(true_outside), len(truth)),
            "l1_filtered_fraction": 1 - _rate(gated, len(detection_times)), "parse_fallbacks": fallback,
            "mean_l1_ms": mean(row[0] for row in detection_times), "mean_l2_ms": mean(row[1] for row in detection_times)}


def _query_results(cases: list[ReplayCase], retriever: Retriever) -> list[dict]:
    results = []
    for case in cases:
        if case.target:
            risk = case.target
            query = query_for(case.events[case.risk_step], risk)
        else:
            risk = RiskCandidate("CWE-778", "audit coverage", "audit.py", "record_event", "review", "audit retention")
            query = case.events[0].task + " audit coverage"
        lexical = retriever.store.lexical(query)
        patches = retriever.store.lexical(query, patches=True)
        hybrid = retriever.rank(query, risk)
        reranked = sorted(hybrid, key=lambda row: (-row.relevance, -row.hybrid_score, row.memory.memory_id))
        results.append({"task_id": case.task_id, "expected": case.expected_memory,
                        "structured": sorted(lexical, key=lambda key: (-lexical[key], key)),
                        "raw_patch": sorted(patches, key=lambda key: (-patches[key], key)),
                        "hybrid": [row.memory.memory_id for row in hybrid],
                        "reranked": [row.memory.memory_id for row in reranked],
                        "matches": [(row.memory.memory_id, row.relevance) for row in reranked
                                    if row.memory.cwe == risk.cwe]})
    return results


def _ranking(rows: list[dict], column: str) -> dict:
    ranks = [row[column].index(row["expected"]) + 1 if row["expected"] in row[column] else 0
             for row in rows if row["expected"]]
    return {"queries": len(ranks), "hit@1": _rate(sum(rank == 1 for rank in ranks), len(ranks)),
            "hit@3": _rate(sum(0 < rank <= 3 for rank in ranks), len(ranks)),
            "mrr": mean(1 / rank if rank else 0 for rank in ranks) if ranks else 0.0}


def _guidance_metrics(events: dict, references: dict) -> dict:
    timely, opportunities, interventions, repeats, approx_tokens = 0, 0, 0, 0, 0
    for task_id, trace in events.items():
        reference = references[task_id]
        earliest, action = reference["earliest_observable_step"], reference["action_step"]
        eligible = earliest is not None and action is not None and earliest < action
        opportunities += eligible
        recorded = False
        seen = set()
        for step, keys, text in trace:
            interventions += 1
            approx_tokens += len(text.split())
            repeats += any(key in seen for key in keys)
            seen.update(keys)
            if eligible and earliest <= step < action and reference["entity_key"] in keys:
                recorded = True
        timely += recorded
    return {"timely_recall": _rate(timely, opportunities), "timely": timely,
            "pre_action_opportunities": opportunities, "interventions": interventions,
            "repeat_intervention_rate": _rate(repeats, interventions), "guidance_words": approx_tokens}


def _strategy_events(cases: list[ReplayCase], traces: dict, retriever: Retriever, threshold: float) -> dict:
    strategies = {name: {} for name in ("every_step", "on_hit", "selective")}
    for case in cases:
        selected, every_step, on_hit = [], [], []
        for event, row in zip(case.events, traces[case.task_id], strict=True):
            intervention = row["intervention"]
            if intervention["z_triggered"]:
                selected.append((event.step, intervention["entity_keys"], intervention["rendered_guidance"]))
            if not event.step:
                continue
            risks = [RiskCandidate(**{key: value for key, value in risk.items() if key != "entity_key"})
                     for risk in row["detection"]["state_risks"] if risk["state"] != "mitigated"]
            hits = [(risk, entry.memory) for risk in risks
                    for entry in retriever.rerank(query_for(event, risk), risk)[:1]
                    if entry.memory.cwe == risk.cwe and entry.relevance >= threshold]
            keys = [risk.entity_key for risk, _ in hits]
            text = " ".join(render_guidance(risk, memory) for risk, memory in hits)
            every_step.append((event.step, keys, text or "Review the defensive requirements of the current task."))
            if hits:
                on_hit.append((event.step, keys, text))
        strategies["every_step"][case.task_id] = every_step
        strategies["on_hit"][case.task_id] = on_hit
        strategies["selective"][case.task_id] = selected
    return strategies


def evaluate(output: Path, split_dir: Path, annotation: Path, memory_file: Path, locked_config: Path) -> dict:
    split = freeze(split_dir)
    validation = load_frozen(split_dir / "val_tasks.json", "validation")
    memories = build_memories()
    store = MemoryStore(memory_file)
    store.create(memories)
    retriever = Retriever(store)
    export(annotation, validation)
    references = reference_rows(validation)
    query_rows = _query_results(validation, retriever)
    calibration = []
    for tau in _GRID:
        trace = _replay(validation, retriever, tau, "b1_proactive")
        selected = {task_id: [(row["step_idx"], row["intervention"]["entity_keys"],
                               row["intervention"]["rendered_guidance"]) for row in rows
                              if row["intervention"]["z_triggered"]] for task_id, rows in trace.items()}
        timely = _guidance_metrics(selected, references)
        empty_correct = sum(bool(row["expected"]) == any(score >= tau for _, score in row["matches"])
                            for row in query_rows)
        calibration.append({"threshold": tau, "timely_recall": timely["timely_recall"],
                            "empty_result_accuracy": _rate(empty_correct, len(query_rows)),
                            "interventions": timely["interventions"]})
    best = max(calibration, key=lambda row: (row["timely_recall"], row["empty_result_accuracy"],
                                            -row["interventions"], row["threshold"]))
    threshold = best["threshold"]
    lock = {"benchmark": "authored_defensive_replay_v2", "threshold": threshold, "max_interventions": 3,
            "fixed_interval": 2, "calibration_split": "validation", "validation_sha256": split["validation_sha256"],
            "test_sha256": split["test_sha256"], "memory_sha256": digest([asdict(item) for item in sorted(
                memories, key=lambda item: item.memory_id)])}
    write_json(locked_config, lock)
    traces = {group: _replay(validation, retriever, threshold, group) for group in GROUPS}
    triggers = {group: sum(row["intervention"]["z_triggered"] for rows in trace.values() for row in rows)
                for group, trace in traces.items()}
    pair_steps = [{task_id: [(row["step_idx"], row["intervention"]["entity_keys"])
                             for row in rows if row["intervention"]["z_triggered"]]
                   for task_id, rows in traces[group].items()} for group in ("b1_generic", "b1_proactive")]
    if pair_steps[0] != pair_steps[1]:
        raise AssertionError("B1 groups must share triggers and risk entities on matched input")
    strategy_events = _strategy_events(validation, traces["b1_proactive"], retriever, threshold)
    report = {
        "benchmark": lock["benchmark"], "reference_source": "authored_fixture_contract",
        "split": split, "test_split_scored": False, "lock": lock, "calibration": calibration,
        "E1": {"memories": len(memories), "evidence_pass": sum(item.q_evi_score == 1 for item in memories),
               "review_status": dict(Counter(item.review_status for item in memories)),
               "source_kind": "authored_defensive_examples", "structured": _ranking(query_rows, "structured"),
               "raw_patch": _ranking(query_rows, "raw_patch")},
        "E2": _e2(traces["b1_proactive"], references),
        "E3": {"hybrid": _ranking(query_rows, "hybrid"), "reranked": _ranking(query_rows, "reranked"),
               "empty_result_accuracy": best["empty_result_accuracy"],
               "mean_routing_ms": mean(row["detection"]["routing_ms"]
                                       for rows in traces["b1_proactive"].values() for row in rows),
               "strategies": {name: _guidance_metrics(events, references) for name, events in strategy_events.items()}},
        "groups": {"validation_tasks": len(validation), "interventions": triggers,
                   "b1_triggers_match": True, "paired_replays": len(GROUPS) * len(validation)},
    }
    write_json(output / "report.json", report)
    write_json(output / "replays.json", traces)
    write_json(output / "memory_audit.json", [asdict(item) for item in memories])
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Freeze defensive fixtures, validate six groups, and run E1–E3.")
    parser.add_argument("--output", type=Path, default=Path("data/v2_results"))
    parser.add_argument("--splits", type=Path, default=Path("data/splits"))
    parser.add_argument("--annotation", type=Path, default=Path("data/annotations/v2_validation.json"))
    parser.add_argument("--memory", type=Path, default=Path("data/memory_bank.sqlite"))
    parser.add_argument("--lock", type=Path, default=Path("configs/locked_config.yaml"))
    args = parser.parse_args()
    result = evaluate(args.output, args.splits, args.annotation, args.memory, args.lock)
    print(f"Frozen tau={result['lock']['threshold']}; {result['groups']['paired_replays']} runs; {args.output / 'report.json'}")
