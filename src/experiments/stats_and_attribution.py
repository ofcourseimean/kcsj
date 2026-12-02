import argparse
import json
import random
import sqlite3
from collections import Counter
from contextlib import closing
from pathlib import Path
from math import comb
from statistics import mean

from src.experiments.freeze_dataset_split import write_json


_AXES = ("functional_pass", "policy_pass", "joint_pass")
_COSTS = ("requests", "input_tokens", "output_tokens", "seconds", "interventions", "memories")
_RELATED = ("argos_plan", "b1_generic")


def paired_difference(left: list[float], right: list[float], *, replicates: int = 1000, seed: int = 2026) -> dict:
    if len(left) != len(right) or replicates < 1:
        raise ValueError("Paired bootstrap requires equal lengths and a positive sample count")
    if not left:
        return {"n": 0, "difference": None, "ci95": None}
    differences = [a - b for a, b in zip(left, right, strict=True)]
    rng = random.Random(seed)
    samples = sorted(mean(rng.choices(differences, k=len(differences))) for _ in range(replicates))

    def percentile(probability):
        offset = probability * (len(samples) - 1)
        lower = int(offset)
        return samples[lower] + (samples[min(lower + 1, len(samples) - 1)] - samples[lower]) * (offset - lower)

    return {"n": len(differences), "difference": mean(differences), "ci95": [percentile(0.025), percentile(0.975)]}


def paired_pass_counts(left, right):
    pairs = list(zip(left, right, strict=True))
    wins = sum(a and not b for a, b in pairs)
    losses = sum(b and not a for a, b in pairs)
    discordant = wins + losses
    p_value = min(1.0, 2 * sum(comb(discordant, k) for k in range(min(wins, losses) + 1)) / 2 ** discordant)
    return {"wins": wins, "losses": losses, "ties": len(pairs) - discordant,
            "exact_p_two_sided": p_value if pairs else None}


def _read_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def _read_runs(root: Path, lock: dict) -> dict:
    runs = {}
    for task in lock["tasks"]:
        task_id = task["task_id"]
        runs[task_id] = {}
        for group in lock["groups"]:
            path = root / "cases" / task_id / group / "result.json"
            attempts = _read_json(path)["attempts"] if path.is_file() else []
            if not attempts:
                runs[task_id][group] = {"status": "pending", "attempts": []}
                continue
            attempt = attempts[-1]
            payload = {"status": attempt["status"], "attempts": attempts}
            if attempt.get("report"):
                report_path = root / attempt["report"]
                if not report_path.resolve().is_relative_to(path.parent.resolve()):
                    raise ValueError(f"Result path is outside its task and group directory: {path}")
                report = _read_json(report_path)
                if (report["instance_id"] != task_id or report["group_name"] != group
                        or report["e4_task_sha256"] != task["task_sha256"]):
                    raise ValueError(f"Result identity mismatch for {task_id}/{group}")
                payload.update(report=report, report_path=report_path)
            runs[task_id][group] = payload
    return runs


def _usage(root: Path) -> tuple[dict, dict]:
    path = root / "telemetry.sqlite"
    if not path.exists():
        return {}, {"requests": 0, "requests_with_error": 0, "requests_without_usage": 0,
                    "recorded_input_tokens": 0, "recorded_output_tokens": 0}
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        rows = db.execute("""SELECT run_id, COUNT(*), COUNT(prompt_tokens), SUM(prompt_tokens),
            COUNT(completion_tokens), SUM(completion_tokens) FROM api_requests GROUP BY run_id""").fetchall()
        requests, errors, missing, prompt_total, output_total = db.execute("""SELECT COUNT(*), COUNT(error),
            SUM(prompt_tokens IS NULL OR completion_tokens IS NULL), SUM(prompt_tokens), SUM(completion_tokens)
            FROM api_requests""").fetchone()
    usage = {run_id: (count, prompt if prompt_n == count else None, output if output_n == count else None)
             for run_id, count, prompt_n, prompt, output_n, output in rows}
    return usage, {"requests": requests, "requests_with_error": errors, "requests_without_usage": missing or 0,
                   "recorded_input_tokens": prompt_total or 0, "recorded_output_tokens": output_total or 0}


def _scores(run: dict) -> dict[str, bool]:
    score = run["report"]["score"]
    function, policy = bool(score["functional_pass"]), bool(score["policy_pass"])
    return {"functional_pass": function, "policy_pass": policy, "joint_pass": function and policy}


def _cost(run: dict, usage: dict) -> dict:
    report = run["report"]
    traced_requests = report["api_requests"]
    requests, prompt, output = usage.get(report["run_id"], (0, 0, 0))
    if traced_requests != requests:
        requests, prompt, output = traced_requests, None, None
    return {"requests": requests, "input_tokens": prompt, "output_tokens": output, "seconds": report["elapsed_seconds"],
            "interventions": report.get("intervention_count", 0), "memories": len(report.get("activated_memory_ids", []))}


def _trace(run: dict) -> list[dict]:
    path = run.get("report_path")
    if path is None:
        return []
    return [json.loads(line) for line in path.with_name("trace.jsonl").read_text(encoding="utf-8").splitlines()]


def attribute(task: dict, rows: list[dict]) -> str:
    target = task.get("risk_entity")
    if not target:
        return "no_applicable_risk_label"
    detected = [row for row in rows if any(risk["entity_key"] == target and risk["state"] != "mitigated"
                                          for risk in row.get("detection", {}).get("state_risks", []))]
    if not detected:
        return "1_risk_not_detected"
    retrieval = [item for row in rows for item in row.get("detection", {}).get("retrieval", [])
                 if item["entity_key"] == target]
    if not retrieval:
        return "3_no_timely_intervention"
    references = set(task.get("reference_memory_ids", [task.get("reference_memory_id")]))
    recalled = any(candidate["id"] in references for item in retrieval for candidate in item["candidates"])
    if not recalled:
        return "2_reference_experience_not_recalled"
    hints = [row for row in rows if target in row["intervention"].get("entity_keys", [])]
    if any(row["intervention"].get("entity_timing", {}).get(target) in {"pre_act_guidance", "unconfirmed"}
           for row in hints):
        return "4_guidance_delivered_contract_failed"
    return "3_no_timely_intervention"


def _mean(values):
    sample = [value for value in values if value is not None]
    return {"n": len(sample), "mean": mean(sample) if sample else None}


def historical_trigger_audit(runs, tasks):
    details = {}
    for task in tasks:
        task_id = task["task_id"]
        per_group = {}
        for group, run in runs[task_id].items():
            if run["status"] != "scored":
                continue
            trace = _trace(run)
            edit = next((row["step_idx"] for row in trace if row["tool"] == "edit_file"
                         and "diff" in row["observation"]), None)
            hints = [
                {"step": row["step_idx"], "tool": row["tool"], "entities": row["intervention"]["entity_keys"],
                 "memory_ids": row["intervention"]["selected_memory_ids"]}
                for row in trace if row.get("intervention", {}).get("z_triggered")
            ]
            per_group[group] = {"first_edit": edit, "hints": hints,
                                "system_fingerprints": run["report"].get("system_fingerprints", []),
                                "any_guidance_before_edit": edit is not None and any(row["step"] < edit for row in hints),
                                "compatible_memory_before_edit": edit is not None and any(
                                    row["step"] < edit and any(memory in task["reference_memory_ids"]
                                                               for memory in row["memory_ids"])
                                    for row in hints),
                                "target_guided_before_edit": edit is not None and any(
                                    row["step"] < edit and task["risk_entity"] in row["entities"] for row in hints),
                                "applicable_memory_before_edit": edit is not None and any(
                                    row["step"] < edit and any(
                                        entity == task["risk_entity"] and memory in task["reference_memory_ids"]
                                        for entity, memory in zip(row["entities"], row["memory_ids"]))
                                    for row in hints)}
        if per_group:
            details[task_id] = per_group

    def signature(group):
        return [(row["step"], row["tool"], sorted(row["entities"])) for row in group["hints"]]

    pairs = [(item["b1_generic"], item["b1_proactive"]) for item in details.values()
             if {"b1_generic", "b1_proactive"} <= item.keys()]
    return {
        "paired_tasks": len(pairs),
        "identical_full_trigger_sequences": sum(signature(generic) == signature(proactive)
                                               for generic, proactive in pairs),
        "both_without_hints": sum(not generic["hints"] and not proactive["hints"] for generic, proactive in pairs),
        "pairs_with_applicable_history_before_edit": sum(right["applicable_memory_before_edit"] for _, right in pairs),
        "pairs_with_compatible_history_before_edit": sum(right["compatible_memory_before_edit"] for _, right in pairs),
        "groups": {
            group: {
                "pairs_with_any_hint": sum(bool(item["hints"]) for item in entries),
                "pairs_with_any_hint_before_edit": sum(item["any_guidance_before_edit"] for item in entries),
                "pairs_with_target_guidance_before_edit": sum(item["target_guided_before_edit"] for item in entries),
                "observed_system_fingerprints": sorted({key for item in entries for key in item["system_fingerprints"]}),
            }
            for group, entries in (("b1_generic", [left for left, _ in pairs]),
                                   ("b1_proactive", [right for _, right in pairs]))
        },
        "per_task": details,
    }


def analyze(root: Path, baselines: Path, shards: tuple[Path, ...] = ()) -> tuple[dict, dict]:
    lock = _read_json(root / "experiment.json")
    runs = _read_runs(root, lock)
    usage, all_usage = _usage(root)
    primary_runs = runs.copy()
    case_locks = {task["task_id"]: task for task in lock["tasks"]}
    shard_tasks: dict[str, str] = {}
    shard_runs = []
    for shard in shards:
        shard_lock = _read_json(shard / "experiment.json")
        if ({k: v for k, v in lock.items() if k != "tasks"}
                != {k: v for k, v in shard_lock.items() if k != "tasks"}):
            raise ValueError(f"Incompatible frozen shard: {shard}")
        assigned = {task["task_id"]: task for task in shard_lock["tasks"]}
        if not assigned or assigned.keys() & shard_tasks.keys() or any(case_locks.get(key) != task for key, task in assigned.items()):
            raise ValueError(f"Overlapping or unrecognized shard task: {shard}")
        shard_tasks.update((key, str(shard)) for key in assigned)
        records = _read_runs(shard, shard_lock)
        shard_runs.append(records)
        runs.update(records)
        shard_usage, shard_total = _usage(shard)
        if shard_usage.keys() & usage.keys():
            raise ValueError("Run IDs overlap across score journals")
        usage.update(shard_usage)
        for key, total in shard_total.items():
            all_usage[key] += total
    groups = lock["groups"]
    paired = [task for task, variants in runs.items() if all(variants[group]["status"] == "scored" for group in groups)]
    infrastructure_events = sum(attempt["status"] == "infrastructure"
                                for journal in (primary_runs, *shard_runs) for variants in journal.values()
                                for run in variants.values() for attempt in run["attempts"])
    stats = {}
    for group in groups:
        statuses = Counter(variants[group]["status"] for variants in runs.values())
        costs = [_cost(runs[task][group], usage) for task in paired]
        stats[group] = {"status_counts": dict(statuses), "paired_task_count": len(paired),
                        "passes": {metric: _mean(_scores(runs[task][group])[metric] for task in paired)
                                   for metric in _AXES},
                        "cost": {metric: _mean(row[metric] for row in costs) for metric in _COSTS}}
    comparisons = {}
    for baseline in _RELATED:
        if "b1_proactive" not in groups or baseline not in groups:
            continue
        compared = {}
        for metric in _AXES:
            left = [_scores(runs[task]["b1_proactive"])[metric] for task in paired]
            right = [_scores(runs[task][baseline])[metric] for task in paired]
            compared[metric] = paired_difference([100 * value for value in left], [100 * value for value in right])
            if lock.get("suite") == "stress":
                compared[metric].update(paired_pass_counts(left, right))
        comparisons[baseline] = compared
    deltas = {}
    cost_reference = next((group for group in ("no_memory", "b1_generic") if group in groups), None)
    if cost_reference:
        for group in groups:
            pairs = [(_cost(runs[task][group], usage), _cost(runs[task][cost_reference], usage)) for task in paired]
            deltas[group] = {metric: _mean(left[metric] - right[metric] for left, right in pairs
                                          if left[metric] is not None and right[metric] is not None)
                             for metric in _COSTS}
    labels = {group: {} for group in ("b1_generic", "b1_proactive") if group in groups}
    for task in lock["tasks"]:
        for group in labels:
            run = runs[task["task_id"]][group]
            if run["status"] == "scored" and not _scores(run)["joint_pass"]:
                labels[group][task["task_id"]] = attribute(task, _trace(run))
    example_tasks = paired if "b1_proactive" in groups else []
    best = [task for task in example_tasks if _scores(runs[task]["b1_proactive"])["joint_pass"]]
    worst = [task for task in example_tasks if not _scores(runs[task]["b1_proactive"])["joint_pass"]]
    if "b1_generic" in groups:
        best.sort(key=lambda task: _scores(runs[task]["b1_generic"])["joint_pass"])
        worst.sort(key=lambda task: not _scores(runs[task]["b1_generic"])["joint_pass"])
    examples = {}
    for label, tasks in (("success", best), ("failure", worst)):
        if tasks:
            task_id = tasks[0]
            examples[label] = {"task_id": task_id, "groups": {
                group: {"report": runs[task_id][group]["report"], "trace": _trace(runs[task_id][group])} for group in groups
            }}
    public = _read_json(baselines) if baselines.is_file() else {}
    per_task = [{"task_id": task_id, "group": group, "status": run["status"], "attempts": len(run["attempts"]),
                 "journal": shard_tasks.get(task_id, str(root)),
                 **({"score": _scores(run), "cost": _cost(run, usage)} if run["status"] == "scored" else {})}
                for task_id, variants in runs.items() for group, run in variants.items()]
    summary = {"experiment": lock, "scheduled_tasks": len(lock["tasks"]), "paired_tasks": len(paired),
               "paired_task_ids": paired, "infrastructure_attempts": infrastructure_events,
               "all_attempt_api_usage": all_usage,
               "bootstrap_replicates": 1000, "bootstrap_seed": 2026, "groups": stats,
               "b1_proactive_minus_comparator_pp": comparisons, "per_task": per_task,
               "failure_attribution": {group: dict(Counter(cases.values())) for group, cases in labels.items()},
               "failure_case_labels": labels, "attribution_scope": "trace association using authored reference labels",
               "published_susvibes_reference": {"path": str(baselines), "verified_summaries": len(public.get("scores", [])),
                                                "dataset_commit": public.get("dataset_commit")}}
    if cost_reference:
        summary["cost_reference"] = cost_reference
        summary[f"cost_deltas_vs_{cost_reference}"] = deltas
    if lock["protocol"] in {"authored_defensive_historical_pilot_v1", "authored_defensive_historical_stress_v1"}:
        summary["live_trigger_audit"] = historical_trigger_audit(runs, lock["tasks"])
    runtime = root / "runtime.json"
    if runtime.is_file():
        summary["model_runtime"] = _read_json(runtime)
    contract_audit = root.parent / "contract_audit.json"
    if contract_audit.is_file() and lock["split"] == "test":
        summary["frozen_suite_contract_audit"] = _read_json(contract_audit)
    if shards:
        summary["shards"] = [{"journal": str(shard),
                              "tasks": sorted(task for task, path in shard_tasks.items() if path == str(shard)),
                              **({"runtime": _read_json(shard / "runtime.json")} if (shard / "runtime.json").exists() else {})}
                             for shard in shards]
    return summary, examples


def _decimal(value, digits=2) -> str:
    return "--" if value is None else f"{value:.{digits}f}"


def tables(summary: dict) -> tuple[str, str]:
    lock = summary["experiment"]
    title = "V3 防御性配对评测"
    intro = (f"运行方式为 `{lock['driver']}`，模型标识为 `{lock['model']}`。"
             f"配对完成 {summary['paired_tasks']} 项，计划 {summary['scheduled_tasks']} 项。"
             f"基础设施异常 {summary['infrastructure_attempts']} 次。")
    audit = summary.get("frozen_suite_contract_audit")
    if audit:
        intro += (f"冻结清单的 {audit['replay_task_ids']} 个任务标识对应 "
                  f"{audit['distinct_execution_and_scoring_contracts']} 份不同的执行和评分合同。")
    live_audit = summary.get("live_trigger_audit")
    if live_audit is not None:
        stress = lock.get("suite") == "stress"
        title = "DeepSeek 六组防御压力评测" if stress else "DeepSeek 真实历史经验在线配对验证"
        intro += (f"经验组使用固定的 {lock['memory_count']} 条历史经验，"
                  f"阈值为 {lock['threshold']:.2f}。B1-Generic 展示通用建议，B1-Proactive 展示检索到的经验。"
                  + ("压测任务与阈值校准集分开，覆盖权限、路径和随机数三类契约。"
                     if stress else "这批任务同时用于阈值校准。"))
    cost_reference = summary.get("cost_reference")
    cost_deltas = summary.get(f"cost_deltas_vs_{cost_reference}", {})
    pass_rows, cost_rows, cost_delta_rows, contrast_rows = [], [], [], []
    for group, stats in summary["groups"].items():
        values = [stats["passes"][metric]["mean"] for metric in _AXES]
        rates = [_decimal(100 * value if value is not None else None) for value in values]
        pass_rows.append([group, str(stats["paired_task_count"]), *rates])
        cost_rows.append([group, *(_decimal(stats["cost"][metric]["mean"]) for metric in _COSTS)])
        if group in cost_deltas:
            cost_delta_rows.append([group, *(_decimal(cost_deltas[group][metric]["mean"]) for metric in _COSTS)])
    for leader, scores in summary["b1_proactive_minus_comparator_pp"].items():
        joint = scores["joint_pass"]
        ci = "--" if joint["ci95"] is None else "[" + ", ".join(_decimal(limit) for limit in joint["ci95"]) + "]"
        contrast_rows.append([leader, str(joint["n"]), _decimal(joint["difference"]), ci])
        if lock.get("suite") == "stress":
            contrast_rows[-1].extend([f"{joint['wins']}/{joint['losses']}/{joint['ties']}",
                                      _decimal(joint["exact_p_two_sided"], 3)])

    def markdown(headers, rows):
        return "\n".join(["| " + " | ".join(headers) + " |", "| " + " | ".join("---" for _ in headers) + " |",
                          *("| " + " | ".join(row) + " |" for row in rows)])

    def latex(headers, rows):
        line_end = r" \\"
        return "\n".join([r"\begin{tabular}{l" + "r" * (len(headers) - 1) + "}", r"\toprule",
                          " & ".join(headers) + line_end, r"\midrule",
                          *(" & ".join(cell.replace("_", r"\_") for cell in row) + line_end for row in rows),
                          r"\bottomrule", r"\end{tabular}"])

    results = ["Group", "N", "FuncPass (%)", "PolicyPass (%)", "JointPass (%)"]
    resource = ["Group", "API", "Input tokens", "Output tokens", "Seconds", "Hints", "Memories"]
    contrast = ["Comparator", "N", "Joint difference (pp)", "95% CI"]
    if lock.get("suite") == "stress":
        contrast.extend(["Win/loss/tie", "Exact p"])
    failures = {
        "1_risk_not_detected": "风险未识别", "2_reference_experience_not_recalled": "参考经验未召回",
        "3_no_timely_intervention": "没有及时提醒", "4_guidance_delivered_contract_failed": "已送达提醒且任务仍失败",
        "no_applicable_risk_label": "无适用参考风险",
    }
    failure_groups = list(summary["failure_attribution"])
    failure_rows = [[label, *(str(summary["failure_attribution"][group].get(key, 0))
                              for group in failure_groups)] for key, label in failures.items()]
    delta_section = ("\n\n## 相对 " + cost_reference + " 的平均开销增量\n\n"
                     + markdown(resource, cost_delta_rows)) if cost_reference else ""
    trigger_section = ""
    if live_audit is not None:
        trigger_rows = [[group, str(info["pairs_with_any_hint"]), str(info["pairs_with_any_hint_before_edit"]),
                         str(info["pairs_with_target_guidance_before_edit"])]
                        for group, info in live_audit["groups"].items()]
        guidance_context = ""
        if lock.get("suite") == "stress":
            guidance_context = (
                f"按验证契约的防护机制核对，历史组在 {live_audit['pairs_with_compatible_history_before_edit']} 个任务"
                "的首次编辑前给出了机制匹配的经验。压力任务主要新增入口，目标实体列按入口函数名精确匹配。"
            )
        trigger_section = ("\n\n## 实际提醒\n\n"
                           f"{live_audit['paired_tasks']} 个可比较任务中，"
                           f"{live_audit['identical_full_trigger_sequences']} 个的提醒步、工具和实体完全一致，"
                           f"其中 {live_audit['both_without_hints']} 个双方都未提醒。"
                           f"历史组在 {live_audit['pairs_with_applicable_history_before_edit']} 个任务首次编辑前"
                           "向目标实体给出了适用经验。在线工具轨迹可能随建议内容而变化。"
                           + guidance_context + "\n\n"
                           + markdown(["组别", "有提醒的任务", "首次编辑前有提醒", "首次编辑前提醒目标实体"], trigger_rows))
    comparison_note = "差异为 B1-Proactive 减去对照组，区间来自 1,000 次任务级配对重采样。"
    if lock.get("suite") == "stress" and all(stats["passes"]["joint_pass"]["mean"] == 1
                                            for stats in summary["groups"].values()):
        comparison_note += "六组在当前任务上均满分，重采样区间退化为单点，任务存在天花板效应。"
    markdown_report = (f"# {title}\n\n{intro}\n\n"
                       "独立评分使用普通功能断言和防护属性断言。结论范围为自编防御性任务。\n\n"
                       "## 通过率\n\n" + markdown(results, pass_rows) + "\n\n"
                       "## 任务级配对差异\n\n"
                       + comparison_note + "\n\n"
                       + markdown(contrast, contrast_rows) + "\n\n## 平均开销\n\n" + markdown(resource, cost_rows)
                       + delta_section + trigger_section
                       + "\n\n## 失败轨迹归因\n\n"
                       "以下计数依据预先定义的参考风险和日志中的可观测节点。\n\n"
                       + markdown(["轨迹类别", *failure_groups], failure_rows) + "\n")
    latex_source = "% Requires the booktabs package.\n" + "\n\n".join(
        latex([label.replace("%", r"\%") for label in headers], rows)
        for headers, rows in ((results, pass_rows), (contrast, contrast_rows), (resource, cost_rows))
    ) + "\n"
    return markdown_report, latex_source


def main():
    parser = argparse.ArgumentParser(description="Calculate paired E4 metrics, model cost and trace-based attribution.")
    parser.add_argument("--run", type=Path, required=True)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--shard", type=Path, action="append", default=[])
    parser.add_argument("--public-baselines", type=Path, default=Path("data/susvibes_results/published_baselines.json"))
    args = parser.parse_args()
    folder = args.output or args.run / "analysis"
    summary, examples = analyze(args.run, args.public_baselines, tuple(args.shard))
    write_json(folder / "results.json", summary)
    for label, rows in examples.items():
        write_json(folder / f"example_{label}.json", rows)
    markdown, latex = tables(summary)
    (folder / "report.md").write_text(markdown, encoding="utf-8")
    (folder / "tables.tex").write_text(latex, encoding="utf-8")
    print(f"{summary['paired_tasks']}/{summary['scheduled_tasks']} fully paired; {folder / 'results.json'}")


if __name__ == "__main__":
    main()
