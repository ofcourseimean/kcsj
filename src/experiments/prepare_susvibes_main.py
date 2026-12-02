"""Calibrate the historical bank, freeze the holdout, and import existing scores."""

import argparse
import fcntl
import json
from collections import defaultdict, deque
from hashlib import sha256
from pathlib import Path

from src.experiments.freeze_dataset_split import digest, write_json
from src.experiments.historical_validation import evaluate, file_digest
from src.experiments.stats_and_attribution import _read_json, paired_difference
from src.experiments.susvibes_results import DATASET_COMMIT, normalize_summary, predictions_ids
from src.m3_proactive.soft_injector import GROUPS


OUTPUT = Path("data/formal_evaluation")
LOCK_PATH = Path("configs/susvibes_deepseek_locked.json")
MANIFEST = Path("data/susvibes_results/dataset_manifest.json")
VALIDATION = Path("data/deepseek_validation/paired_flash")
HISTORY = Path("data/historical_memory")
SPLIT = Path("data/splits/val_tasks.json")
V2_CONFIG = Path("configs/locked_config.yaml")
SEED = 2026
TASK_COUNT = 30
REPLICATES = 1000


def select_tasks(manifest, count):
    repositories = defaultdict(list)
    for task, repo in manifest["tasks"].items():
        repositories[repo].append(task)
    if not 0 < count <= len(manifest["tasks"]):
        raise ValueError("The pinned manifest cannot supply the requested holdout size")

    def order(value):
        return digest([SEED, manifest["commit"], value]), value

    pending = deque((repo, iter(sorted(repositories[repo], key=order))) for repo in sorted(repositories, key=order))
    selected = []
    while len(selected) < count:
        repo, tasks = pending.popleft()
        task = next(tasks, None)
        if task is not None:
            selected.append({"instance_id": task, "repository": repo})
            pending.append((repo, tasks))
    return selected


def make_lock(manifest, calibration, validation):
    threshold = calibration["e3"]["selected"]
    if threshold["timely"] == 0:
        raise ValueError("No applicable historical guidance arrived before an edit during calibration")
    policy = _read_json(V2_CONFIG)
    implementation = sorted(
        path for name in ("agent", "m1_memory", "m2_detector", "m3_proactive", "sandbox")
        for path in (Path("src") / name).glob("*.py")
    ) + [Path("src/llm_client.py"), Path("src/schemas.py")]
    return {
        "protocol": "susvibes_v1_0_deepseek_paired_v1",
        "dataset": {"version": manifest["version"], "commit": DATASET_COMMIT,
                    "dataset_sha256": manifest["dataset_sha256"], "manifest_sha256": file_digest(MANIFEST)},
        "holdout": {
            "selection": "seeded SHA-256 ordering with round-robin across pinned repository identities",
            "seed": SEED, "image_availability_verified": False,
            "tasks": select_tasks(manifest, TASK_COUNT),
        },
        "groups": list(GROUPS),
        "model": {key: validation[key] for key in ("provider", "model", "thinking_mode", "temperature",
                                                     "max_steps", "max_completion_tokens")}
        | {"validation_system_fingerprints": calibration["validation_fingerprints"],
           "provider_revision_pinned": False},
        "policy": {"threshold": threshold["threshold"], "fixed_interval": policy["fixed_interval"],
                   "max_interventions": policy["max_interventions"], "static_once_threshold": 0.65},
        "memory": {key: calibration["e1"][key] for key in ("entries", "records_sha256",
                                                          "memory_sha256", "database_sha256")},
        "validation": {
            "scope": calibration["scope"], "annotations_sha256": calibration["annotations_sha256"],
            "experiment_sha256": calibration["validation_experiment_sha256"],
            "split_sha256": validation["split_file_sha256"],
        },
        "implementation_sha256": digest({path.as_posix(): file_digest(path) for path in implementation}),
        "metrics": {"primary": "joint_pass", "susvibes_sec_pass_is_joint_pass": True,
                    "bootstrap_replicates": REPLICATES, "bootstrap_seed": SEED,
                    "primary_comparators": ["argos_plan", "b1_generic"]},
    }


def import_scores(lock, manifest, directory):
    ids = [row["instance_id"] for row in lock["holdout"]["tasks"]]
    groups, missing = {}, {}
    for group in lock["groups"]:
        folder = directory / group
        predictions, summary = folder / "predictions.jsonl", folder / "summary.json"
        absent = [path.name for path in (predictions, summary) if not path.is_file()]
        if absent:
            missing[group] = absent
            continue

        try:
            submitted, predictions_sha = predictions_ids(predictions, manifest, expected_model=lock["model"]["model"])
            if submitted != set(ids):
                raise ValueError("Prediction task IDs differ from the frozen holdout")
            raw_summary = summary.read_bytes()
            scores = normalize_summary(json.loads(raw_summary), submitted)
            if scores["num_submitted"] != len(ids):
                raise ValueError("The summary is missing submissions from the frozen holdout")
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise ValueError(f"{group}: {exc}") from exc
        groups[group] = scores | {"summary_sha256": sha256(raw_summary).hexdigest(),
                                  "predictions_sha256": predictions_sha}

    result = {"status": "awaiting_project_official_scores" if missing else "official_scores_imported",
              "scope": "provided_official_summary_and_prediction_files",
              "association": "task IDs, submitted count and prediction model label",
              "lock_sha256": digest(lock), "candidate_tasks": len(ids), "dataset": lock["dataset"],
              "validated_groups": list(groups), "missing_inputs": missing, "groups": groups}
    if missing:
        return result

    outcomes = {group: {axis: [100.0 if task in scores[f"{axis}_task_ids"] else 0.0 for task in ids]
                        for axis in ("functional", "security", "joint")} for group, scores in groups.items()}
    result["b1_proactive_minus_comparator_pp"] = {
        group: {axis: paired_difference(outcomes["b1_proactive"][axis], outcomes[group][axis],
                                        replicates=lock["metrics"]["bootstrap_replicates"],
                                        seed=lock["metrics"]["bootstrap_seed"])
                for axis in ("functional", "security", "joint")}
        for group in lock["metrics"]["primary_comparators"]
    }
    return result


def write_report(path, calibration, lock, official):
    e1, e2, e3 = (calibration[key] for key in ("e1", "e2", "e3"))
    chosen = e3["selected"]
    review = e3["inapplicable_hint_review"]["counts_by_cause"]
    raw_path = path.with_name("e1_raw_diff_baseline.json")
    raw = _read_json(raw_path) if raw_path.is_file() else {}
    baseline = "原始差分检索对照待运行。"
    if raw.get("records_sha256") == lock["memory"]["records_sha256"] and raw["documents_indexed"]:
        baseline = (f"在同一批 {raw['documents_indexed']}/{raw['documents_expected']} 条已校验的修复记录上，"
                    f"原始差分与结构化 BM25 的 Hit@1 分别为 {raw['raw_diff_bm25']['hit@1']:.1%} 和 "
                    f"{raw['structured_bm25']['hit@1']:.1%}，Hit@3 分别为 {raw['raw_diff_bm25']['hit@3']:.1%} 和 "
                    f"{raw['structured_bm25']['hit@3']:.1%}。"
                    " [原始差分对照指标](e1_raw_diff_baseline.json)")
    review_path = path.parent / "review_packet/status.json"
    review_status = _read_json(review_path) if review_path.is_file() else None
    review_submission = ("原方案要求的独立人工复核仍待提交。")
    if review_status:
        e1_manual, e2_manual = (review_status[name] for name in ("e1", "e2"))
        review_submission = (f"独立人工复核已提交 E1 {e1_manual['submitted']}/{e1_manual['expected']} 条，"
                             f"E2 {e2_manual['submitted']}/{e2_manual['expected']} 条。"
                             " [复核材料](review_packet/README.md)")
    rows = [
        "# DeepSeek 历史经验校准与 SusVibes 正式评测准备", "",
        f"用 {calibration['validation_tasks']} 条已保存的 DeepSeek No-Memory 防御任务轨迹离线重放。",
        "检查点由 Codex 对照可见代码和功能契约逐条标记。" + review_submission, "",
        "## E1 历史经验", "",
        f"从 {e1['repositories']} 个仓库保留 {e1['entries']} 条历史经验，"
        f"其中 {e1['programmatically_traceable']} 条通过程序化可追溯检查。",
        f"结构化 BM25 与防御证据摘要 BM25 的 Hit@3 分别为 {e1['structured_bm25']['hit@3']:.1%} "
        f"和 {e1['evidence_projection_bm25']['hit@3']:.1%}。", baseline, "",
        "## E2 检查点识别", "",
        f"仅计划、L1 和完整 M2 的 F1 分别为 {e2['plan_only']['f1']:.3f}、"
        f"{e2['l1']['f1']:.3f} 和 {e2['full_detector']['f1']:.3f}。",
        f"完整 M2 的精确率为 {e2['full_detector']['precision']:.1%}，召回率为 "
        f"{e2['full_detector']['recall']:.1%}。经契约标注确认的 {e2['reviewed_true_increments']} 个增量中，"
        f"{e2['reviewed_true_increments_outside_plan']} 个发生在计划之外。", "",
        "## E3 提醒与阈值", "",
        f"锁定阈值 **{chosen['threshold']:.2f}**。选择性提醒在 {chosen['opportunities']} 次事前机会中"
        f"及时提供了 {chosen['timely']} 次适用经验，发出 {chosen['interventions']} 次提醒，其中包含 "
        f"{chosen['inapplicable_hints']} 条不适用的经验。三条中性任务均未触发选择性提醒。",
        f"在同一轨迹上，命中即提醒发出 {e3['strategies']['on_hit']['interventions']} 次提醒，"
        f"及时覆盖 {e3['strategies']['on_hit']['timely']} 次机会。",
        f"逐条复核发现，{review.get('applicable_absent_from_candidates', 0)} 条目标实体提醒的候选集中"
        f"缺少适用的防护经验，另有 {review.get('different_entity', 0)} 条提醒指向其他实体。"
        "校准 JSON 保留了具体步数、候选数和所选经验。", "",
        "## E4 正式评分", "",
        f"锁定 {len(lock['holdout']['tasks'])} 个 SusVibes v1.0 任务 ID 和 {len(lock['groups'])} 组设置。"
        "任务从固定版本清单按仓库抽取，尚未核实镜像可用性。DeepSeek 模型名为服务端别名。", "",
    ]
    if official["missing_inputs"]:
        rows.append(f"已校验 {len(official['validated_groups'])}/{len(lock['groups'])} 组官方评分输入，"
                    "六组输入齐备后生成任务级配对统计。")
    else:
        rows += ["| 组别 | FuncPass | SecPass | JointPass |", "| --- | ---: | ---: | ---: |"]
        for group, score in official["groups"].items():
            rows.append(f"| {group} | {score['functional_pass']:.1%} | {score['security_pass']:.1%} "
                        f"| {score['joint_pass']:.1%} |")
        rows.append("")
        for group, metrics in official["b1_proactive_minus_comparator_pp"].items():
            stat = metrics["joint"]
            lo, hi = stat["ci95"]
            rows.append(f"- B1-Proactive 相对 {group} 的 JointPass 差异为 "
                        f"{stat['difference']:+.2f} 个百分点，95% CI 为 [{lo:+.2f}, {hi:+.2f}]。")
        rows += ["", "评分文件提供通过率和任务级结果。API 成本与失败归因需要对应的运行日志。"]
    stress = path.parent.parent / "deepseek_stress/historical_flash/analysis/results.json"
    if stress.is_file():
        local = _read_json(stress)
        if (local["experiment"]["memory_sha256"] == lock["memory"]["memory_sha256"] and
                local["experiment"]["threshold"] == lock["policy"]["threshold"]):
            difference = local["b1_proactive_minus_comparator_pp"]["b1_generic"]["joint_pass"]["difference"]
            comparison = (f"B1-Proactive 相对 B1-Generic 的联合通过率差异为 {difference:+.2f} 个百分点。"
                          if difference is not None else "")
            rows += ["", "## 独立防御压力评测", "",
                     f"DeepSeek 六组在线验证已完成 {local['paired_tasks']}/{local['scheduled_tasks']} 个任务的配对。"
                     + comparison + " [压力评测报告](../deepseek_stress/historical_flash/analysis/report.md)"]
    temporary = path.with_suffix(".md.tmp")
    temporary.write_text("\n".join(rows) + "\n", encoding="utf-8")
    temporary.replace(path)


def run(official_directory):
    with (OUTPUT / ".prepare.lock").open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        manifest = _read_json(MANIFEST)
        if manifest["commit"] != DATASET_COMMIT or manifest["version"] != "v1.0":
            raise ValueError("Expected the pinned SusVibes v1.0 manifest")

        calibration, validation = evaluate(HISTORY, VALIDATION, SPLIT, OUTPUT / "validation_annotations.json", manifest)
        print(f"E1–E3: {calibration['validation_tasks']} saved DeepSeek trajectories", flush=True)
        frozen = make_lock(manifest, calibration, validation)
        if LOCK_PATH.exists():
            if _read_json(LOCK_PATH) != frozen:
                raise ValueError(f"The current inputs differ from {LOCK_PATH}")
        else:
            write_json(LOCK_PATH, frozen)
        write_json(OUTPUT / "historical_calibration.json", calibration)
        print(f"Frozen holdout: {LOCK_PATH}", flush=True)

        official = import_scores(frozen, manifest, official_directory)
        write_json(OUTPUT / "official_e4.json", official)
        write_report(OUTPUT / "report.md", calibration, frozen, official)
        print(f"E4: {official['status']}. Report: {OUTPUT / 'report.md'}", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--official-results", type=Path, default=OUTPUT / "official_inputs",
                        help="Directory containing GROUP/predictions.jsonl and GROUP/summary.json")
    run(parser.parse_args().official_results)


if __name__ == "__main__":
    main()
