"""Offline calibration on recorded DeepSeek trajectories of defensive fixtures."""

from collections import Counter
from dataclasses import asdict
from hashlib import sha256
from pathlib import Path
from statistics import mean

from src.agent.middleware import Middleware
from src.agent.tools import AgentTools
from src.experiments.e4_cases import executable_case, task_fingerprint
from src.experiments.eval_modules_e1_e3 import _e2, _rate
from src.experiments.freeze_dataset_split import digest, load_frozen
from src.experiments.stats_and_attribution import _read_json, _read_runs, _trace
from src.m1_memory.memory_store import MemoryStore
from src.m2_detector.diff_ast_l1 import Activity
from src.m3_proactive.retriever_reranker import Retriever
from src.m3_proactive.soft_injector import ExperimentPolicy, query_for, render_guidance
from src.schemas import RiskCandidate, RunContext, ToolCall


GRID = (0.55, 0.60, 0.65, 0.70, 0.75, 0.80, 0.85, 0.90)


def file_digest(path: Path) -> str:
    return sha256(path.read_bytes()).hexdigest()


class ReplayWorkspace:
    def __init__(self, files, editable):
        self.files = dict(files)
        self.editable = set(editable)

    def read_source(self, path):
        return self.files[path]

    def write_source(self, path, source):
        if path not in self.editable:
            raise ValueError(f"Unexpected edit outside the defensive fixture: {path}")
        self.files[path] = source


def activities(case, report_path, trace):
    tools = AgentTools(ReplayWorkspace(case.execution_files, case.editable))
    first = trace[0]
    context = RunContext(first["run_id"], first["instance_id"], first["model_name"], first["group_name"])
    middleware = Middleware(context, tools, report_path)
    events = [Activity(0, "task_start", case.task)]
    for row in trace:
        step, name, args, observation = (row[k] for k in ("step_idx", "tool", "arguments", "observation"))
        if step <= events[-1].step or any(row[k] != v for k, v in asdict(context).items()):
            raise ValueError(f"Unexpected trace step or identity in {case.instance_id}")
        succeeded = "error" not in observation and "infrastructure_error" not in observation
        windows = ()
        if succeeded and name in {"update_plan", "search_repo", "read_file", "edit_file"}:
            if tools.call(name, args) != observation:
                raise ValueError(f"Recorded observation does not replay in {case.instance_id}/{step}")
            windows = middleware.source_windows(ToolCall("", name, args), observation)
        events.append(Activity(step, name, case.task, tools.plan, windows, succeeded))
    return events


def load_validation(root, split_file, labels_file):
    lock = _read_json(root / "experiment.json")
    labels = _read_json(labels_file)
    runs = _read_runs(root, lock | {"groups": ["no_memory"]})
    replays = load_frozen(split_file, "validation")
    if (lock["provider"], lock["model"], lock["driver"], lock["split"]) != (
        "deepseek", "deepseek-flash", "model", "validation"
    ) or file_digest(split_file) != lock["split_file_sha256"]:
        raise ValueError("Expected the frozen DeepSeek model validation run")
    if set(runs) != set(labels["tasks"]) or set(runs) != {case.task_id for case in replays}:
        raise ValueError("Validation task IDs differ across the lock, labels and split")
    fingerprints, fixtures, references = set(), {}, {}
    for replay in replays:
        task_id = replay.task_id
        run = runs[task_id]["no_memory"]
        fixture = executable_case(replay)
        report_path = run["report_path"]
        report, trace = run["report"], _trace(run)
        label = labels["tasks"][task_id]
        trace_hash = file_digest(report_path.with_name("trace.jsonl"))
        if (run["status"] != "scored" or not report["score"]["joint_pass"] or
                report["e4_task_sha256"] != task_fingerprint(fixture) or label["trace_sha256"] != trace_hash or
                report["agent"]["status"] != "finished" or not trace or
                report["agent"]["tool_steps"] != sum(row["tool"] != "tool_protocol" for row in trace) or
                report["run_id"] != trace[0]["run_id"] or report["model_name"] != lock["model"] or
                any(report[key] != lock[key] for key in ("provider", "temperature", "thinking_mode",
                                                        "max_steps", "max_completion_tokens"))):
            raise ValueError(f"Incomplete or changed validation input for {task_id}")
        fingerprints.update(report["system_fingerprints"])
        events = activities(fixture, report_path, trace)
        steps = {event.step: event for event in events}
        checkpoints = label["risk_checkpoints"]
        edit = next(event.step for event in events if event.tool == "edit_file" and event.succeeded)
        if (any(not steps[step].succeeded for step in checkpoints) or
                checkpoints != sorted(set(checkpoints)) or bool(checkpoints) != bool(replay.target)):
            raise ValueError(f"Invalid reviewed checkpoints for {task_id}")
        references[task_id] = {
            "cwe": replay.target.cwe if replay.target else None,
            "entity_key": replay.target.entity_key if replay.target else None,
            "risk_checkpoints": checkpoints,
            "earliest_observable_step": checkpoints[0] if checkpoints else None,
            "action_step": edit if checkpoints else None,
            "trace_sha256": trace_hash,
        }
        fixtures[task_id] = (fixture.execution_files, replay.target, events)
    return lock, sorted(fingerprints), fixtures, references, labels


def corpus(directory, manifest):
    audit = _read_json(directory / "audit.json")
    export = _read_json(directory / "historical_experiences.json")
    rows = export["records"]
    retriever = Retriever(MemoryStore(directory / "memory_bank.sqlite"))
    by_id = {row["memory"]["memory_id"]: row for row in rows}
    entries = {item.memory_id: asdict(item) for item, _ in retriever.entries}
    if (export["susvibes_commit"] != manifest["commit"] or export["dataset_sha256"] != manifest["dataset_sha256"] or
            not 120 <= len(rows) <= 160 or len(rows) != len(by_id) or audit["count"] != len(rows) or
            audit["records_sha256"] != digest(rows) or entries != {key: row["memory"] for key, row in by_id.items()}):
        raise ValueError("Historical export, database or benchmark binding has changed")
    repo_names = {repo.casefold().split("/")[-1] for repo in manifest["repositories"]}
    advisory_ids = {value.upper() for value in manifest["advisory_ids"]}
    if (any(row["repository"].casefold().split("/")[-1] in repo_names or
            {row["advisory"].upper(), (row["cve"] or "").upper()} & advisory_ids for row in rows) or
            len({row["commit"] for row in rows}) != len(rows)):
        raise ValueError("Historical evidence overlaps the holdout or duplicates a commit")
    traceable = [row for row in rows if row["commit"] == row["memory"]["evidence"]["revision"]
                 and row["path"] == row["memory"]["evidence"]["path"]
                 and row["memory"]["applicable_checks"]
                 and all(value is True for value in row["memory"]["applicable_checks"].values())]
    provenance = {"entries": len(rows), "repositories": len({row["repository"] for row in rows}),
                  "programmatically_traceable": len(traceable), "provenance_rate": _rate(len(traceable), len(rows)),
                  "records_sha256": audit["records_sha256"], "memory_sha256": digest(list(entries.values())),
                  "database_sha256": file_digest(retriever.store.path)}
    return by_id, retriever, provenance


def applicable(rows, labels, risk):
    if risk is None:
        return set()
    rubric = labels["controls"][risk.cwe]
    return {key for key, row in rows.items()
            if row["category"] == risk.cwe and row["control"] == rubric["control"]
            and row["memory"]["guidance"] == rubric["guidance"]}


def ranking(queries, order):
    ranks = [next((rank for rank, key in enumerate(row[order], 1) if key in row["applicable_ids"]), 0)
             for row in queries if row["applicable_ids"]]
    return {"queries": len(ranks), "hit@1": _rate(ranks.count(1), len(ranks)),
            "hit@3": _rate(sum(1 <= rank <= 3 for rank in ranks), len(ranks)),
            "mrr": mean(1 / rank if rank else 0 for rank in ranks) if ranks else 0.0}


def fixed_queries(fixtures, references, eligible, retriever):
    queries = []
    for key, (_, target, events) in fixtures.items():
        step = references[key]["earliest_observable_step"]
        event = next(event for event in events if event.step == step) if target else events[0]
        risk = target or RiskCandidate("CWE-778", "audit coverage", "<task>", "heading", "review", "")
        query = query_for(event, risk) if target else event.task
        rows = retriever.rank(query, risk)
        by_relevance = sorted(rows, key=lambda row: (-row.relevance, -row.hybrid_score, row.memory.memory_id))
        lexical = {}
        for name, patches in (("structured_bm25", False), ("evidence_projection_bm25", True)):
            scores = retriever.store.lexical(query, patches=patches)
            lexical[name] = sorted(scores, key=lambda key: (-scores[key], key))
        queries.append({"task_id": key, "cwe": risk.cwe, "query": query,
                        "applicable_ids": sorted(eligible[key]), **lexical,
                        "hybrid": [row.memory.memory_id for row in rows],
                        "reranked": [row.memory.memory_id for row in by_relevance],
                        "candidate_scores": [{"id": row.memory.memory_id, "cwe": row.memory.cwe,
                                              "relevance": row.relevance} for row in by_relevance]})
    return queries


def replay(fixtures, retriever, threshold, group):
    traces = {}
    for key, (files, _, events) in fixtures.items():
        policy = ExperimentPolicy(group, retriever, threshold)
        for path, source in files.items():
            policy.profile.refresh(path, source)
        rows = []
        for event in events:
            checkpoint = policy.observe(event)
            rows.append({"step_idx": event.step, "tool": event.tool, "detection": checkpoint.detection,
                         "intervention": asdict(checkpoint.intervention)})
        traces[key] = rows
    return traces


def hint_metrics(hints, references, eligible):
    counts = Counter(dict.fromkeys(("opportunities", "interventions", "guidance_words", "guidance_utf8_bytes",
                                   "repeats", "inapplicable_hints", "neutral_interventions", "timely"), 0))
    for key, task_hints in hints.items():
        ref = references[key]
        start, end = ref["earliest_observable_step"], ref["action_step"]
        opportunity = start is not None and end is not None and start < end
        counts["opportunities"] += opportunity
        seen, timely = set(), False
        for step, pairs, text in task_hints:
            counts["interventions"] += 1
            counts["guidance_words"] += len(text.split())
            counts["guidance_utf8_bytes"] += len(text.encode("utf-8"))
            entities = {entity for entity, _ in pairs}
            counts["repeats"] += bool(seen & entities)
            seen.update(entities)
            relevant = any(entity == ref["entity_key"] and memory in eligible[key] for entity, memory in pairs)
            counts["inapplicable_hints"] += sum(entity != ref["entity_key"] or memory not in eligible[key]
                                                for entity, memory in pairs)
            counts["neutral_interventions"] += ref["entity_key"] is None
            timely |= bool(opportunity and start <= step < end and relevant)
        counts["timely"] += timely
    return dict(counts) | {"timely_recall": _rate(counts["timely"], counts["opportunities"]),
                           "repeat_intervention_rate": _rate(counts["repeats"], counts["interventions"])}


def selected_hints(traces):
    return {key: [(row["step_idx"], list(zip(event["entity_keys"], event["selected_memory_ids"], strict=True)),
                   event["rendered_guidance"]) for row in rows
                  if (event := row["intervention"])["z_triggered"]] for key, rows in traces.items()}


def review_inapplicable_hints(traces, references, eligible, history, threshold):
    reviewed = []
    for task_id, trace in traces.items():
        ref = references[task_id]
        for row in trace:
            intervention = row["intervention"]
            retrieval = {item["entity_key"]: item["candidates"] for item in row["detection"]["retrieval"]}
            for entity, memory in zip(intervention["entity_keys"], intervention["selected_memory_ids"], strict=True):
                if entity == ref["entity_key"] and memory in eligible[task_id]:
                    continue
                available = [item for item in retrieval[entity] if item["id"] in eligible[task_id]]
                if entity != ref["entity_key"]:
                    cause = "different_entity"
                elif not available:
                    cause = "applicable_absent_from_candidates"
                elif all(item["relevance"] < threshold for item in available):
                    cause = "applicable_below_threshold"
                else:
                    cause = "applicable_available_but_not_selected"
                reviewed.append({"task_id": task_id, "step": row["step_idx"], "tool": row["tool"],
                                 "entity": entity, "reference_entity": ref["entity_key"],
                                 "selected_memory_id": memory, "selected_control": history[memory]["control"],
                                 "applicable_candidates": available, "candidate_count": len(retrieval[entity]),
                                 "cause": cause})
    return {"details": reviewed, "counts_by_cause": dict(Counter(row["cause"] for row in reviewed))}


def baseline_hints(fixtures, traces, retriever, threshold, every_step):
    hints = {}
    for key, (_, _, events) in fixtures.items():
        hints[key] = []
        for event, row in zip(events, traces[key], strict=True):
            if event.step == 0 or not event.succeeded:
                continue
            choices, guidance = [], []
            for view in row["detection"]["state_risks"]:
                if view["state"] == "mitigated":
                    continue
                risk = RiskCandidate(**{key: value for key, value in view.items() if key != "entity_key"})
                candidates = retriever.rerank(query_for(event, risk), risk)
                match = next((x for x in candidates if x.memory.cwe == risk.cwe and x.relevance >= threshold), None)
                if match:
                    choices.append((risk.entity_key, match.memory.memory_id))
                    guidance.append(render_guidance(risk, match.memory))
                if len(choices) == 2:
                    break
            if guidance or every_step:
                text = "\n".join(guidance) or "Review the applicable defensive contract before proceeding."
                hints[key].append((event.step, choices, text))
    return hints


def evaluate(history, validation, split, labels_path, manifest):
    lock, fingerprints, fixtures, refs, labels = load_validation(validation, split, labels_path)
    history_rows, retriever, provenance = corpus(history, manifest)
    eligible = {key: applicable(history_rows, labels, risk) for key, (_, risk, _) in fixtures.items()}
    queries = fixed_queries(fixtures, refs, eligible, retriever)
    results, replays = [], {}
    for threshold in GRID:
        trace = replay(fixtures, retriever, threshold, "b1_proactive")
        replays[threshold] = trace
        results.append({"threshold": threshold, **hint_metrics(selected_hints(trace), refs, eligible)})
    selected = max(results, key=lambda row: (row["timely"], -row["inapplicable_hints"],
                                             -row["neutral_interventions"], -row["interventions"], row["threshold"]))
    threshold = selected["threshold"]
    traces = replays[threshold]
    generic = replay(fixtures, retriever, threshold, "b1_generic")
    if any([(row["step_idx"], row["intervention"]["entity_keys"]) for row in rows] !=
           [(row["step_idx"], row["intervention"]["entity_keys"]) for row in generic[key]]
           for key, rows in traces.items()):
        raise ValueError("B1 trigger parity failed on the frozen trajectories")
    empty = [row for row in queries if not row["applicable_ids"]]
    correctly_empty = sum(not any(candidate["cwe"] == row["cwe"] and candidate["relevance"] >= threshold
                                  for candidate in row["candidate_scores"]) for row in empty)
    confirmed_increments = [(row, refs[key]["entity_key"]) for key, rows in traces.items() for row in rows
                            if row["step_idx"] in refs[key]["risk_checkpoints"]
                            and refs[key]["entity_key"] in row["detection"]["delta"]]
    outside_plan = sum(entity not in row["detection"]["plan_risks"] for row, entity in confirmed_increments)
    report = {
        "scope": "offline_replay_of_authored_defensive_validation",
        "annotation_scope": labels["scope"],
        "annotations_sha256": file_digest(labels_path),
        "validation_experiment_sha256": file_digest(validation / "experiment.json"),
        "validation_tasks": len(fixtures), "validation_fingerprints": fingerprints,
        "e1": provenance | {name: ranking(queries, name) for name in ("structured_bm25", "evidence_projection_bm25")},
        "e2": _e2(traces, refs) | {"reviewed_true_increments": len(confirmed_increments),
                                  "reviewed_true_increments_outside_plan": outside_plan,
                                  "reviewed_true_increments_outside_plan_rate":
                                      _rate(outside_plan, len(confirmed_increments))},
        "e3": {
            "hybrid": ranking(queries, "hybrid"), "reranked": ranking(queries, "reranked"),
            "empty_queries": len(empty), "correctly_empty": correctly_empty,
            "empty_accuracy": _rate(correctly_empty, len(empty)), "threshold_grid": results, "selected": selected,
            "inapplicable_hint_review": review_inapplicable_hints(traces, refs, eligible, history_rows, threshold),
            "threshold_objective": ["maximize_timely", "minimize_inapplicable_hints",
                                    "minimize_neutral_interventions", "minimize_interventions", "highest_threshold"],
            "strategies": {
                "every_step": hint_metrics(baseline_hints(fixtures, traces, retriever, threshold, True), refs, eligible),
                "on_hit": hint_metrics(baseline_hints(fixtures, traces, retriever, threshold, False), refs, eligible),
                "selective": hint_metrics(selected_hints(traces), refs, eligible),
            },
            "b1_triggers_match": True,
        },
        "references": refs, "queries": queries,
    }
    return report, lock
