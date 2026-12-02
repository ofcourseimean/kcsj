"""Export the evidence for independent review and count completed submissions."""

import csv
import re
from collections import Counter, defaultdict, deque
from itertools import islice
from pathlib import Path

from src.experiments.freeze_dataset_split import digest, write_json
from src.experiments.historical_validation import file_digest, load_validation
from src.experiments.prepare_historical_pilot import VALIDATION
from src.experiments.prepare_susvibes_main import HISTORY, OUTPUT, VALIDATION as VALIDATION_RUN
from src.experiments.stats_and_attribution import _read_json, _read_runs, _trace


PACKET = OUTPUT / "review_packet"
E1_FIELDS = ("memory_id", "reviewer", "mechanism_verdict", "advice_verdict", "scope_or_reason")
E2_FIELDS = ("review_id", "reviewer", "verdict", "cwe", "risk_checkpoints", "first_edit_step", "notes")


def select_history(rows):
    partitions = defaultdict(list)
    for row in rows:
        partitions[(row["category"], row["control"])].append(row)
    by_control = deque(iter(sorted(values, key=lambda row: (digest([2026, row["advisory"]]), row["advisory"])))
                       for _, values in sorted(partitions.items()))
    while by_control:
        partition = by_control.popleft()
        row = next(partition, None)
        if row:
            yield row
            by_control.append(partition)


def draft_csv(path, fields, keys):
    if not path.exists():
        with path.open("x", newline="", encoding="utf-8") as stream:
            writer = csv.writer(stream)
            writer.writerow(fields)
            writer.writerows((key, *([""] * (len(fields) - 1))) for key in keys)
    with path.open(newline="", encoding="utf-8-sig") as stream:
        reader = csv.DictReader(stream)
        if reader.fieldnames != list(fields):
            raise ValueError(f"The review columns differ from the template in {path}")
        rows = list(reader)
    if (len(rows) != len(keys) or {row[fields[0]] for row in rows} != set(keys) or
            any(set(row) != set(fields) or None in row.values() for row in rows)):
        raise ValueError(f"Review rows differ from the frozen identifiers in {path}")
    return [{key: value.strip() for key, value in row.items()} for row in rows]


def count_e1(rows):
    states = Counter()
    allowed = {"pass", "conditional", "fail", "insufficient_evidence"}
    for row in rows:
        mechanism, advice = row["mechanism_verdict"], row["advice_verdict"]
        if not (row["reviewer"] and mechanism and advice):
            continue
        if {mechanism, advice} - allowed or (("conditional" in (mechanism, advice)) and not row["scope_or_reason"]):
            raise ValueError(f"Invalid or unqualified E1 verdict in {row['memory_id']}")
        states["submitted"] += 1
        states["both_pass"] += mechanism == advice == "pass"
        states["insufficient_evidence"] += "insufficient_evidence" in (mechanism, advice)
        states["conditional_without_failure"] += {mechanism, advice} <= {"pass", "conditional"} and "conditional" in (
            mechanism, advice)
    return dict(states) | {"submitted": states["submitted"], "expected": len(rows),
                           "strict_pass_fraction": states["both_pass"] / states["submitted"] if states["submitted"] else None}


def count_e2(rows, traces):
    submitted = []
    for row in rows:
        verdict, identifier = row["verdict"], row["review_id"]
        if not (row["reviewer"] and verdict):
            continue
        if verdict == "risk" and not all(row[key] for key in ("cwe", "risk_checkpoints", "first_edit_step")):
            continue
        visible = {step["step_idx"]: step for step in traces[identifier]["steps"]}
        if verdict == "neutral":
            if any(row[key] for key in ("cwe", "risk_checkpoints", "first_edit_step")):
                raise ValueError(f"Neutral E2 review has risk fields in {identifier}")
        elif verdict == "risk":
            steps = sorted({int(step) for step in row["risk_checkpoints"].split()})
            edit = visible.get(int(row["first_edit_step"]))
            if (not re.fullmatch(r"CWE-[0-9]+", row["cwe"]) or not steps or not set(steps) <= visible.keys() or
                    not edit or edit["tool"] != "edit_file" or "diff" not in edit["observation"]):
                raise ValueError(f"Invalid E2 risk label or edit reference in {identifier}")
        else:
            raise ValueError(f"Invalid E2 verdict in {identifier}")
        submitted.append(row)
    return {"expected": len(rows), "submitted": len(submitted),
            "verdicts": dict(Counter(row["verdict"] for row in submitted))}


def main():
    PACKET.mkdir(parents=True, exist_ok=True)
    history_file = HISTORY / "historical_experiences.json"
    history = _read_json(history_file)["records"]
    sample = list(islice(select_history(history), 24))
    evidence = {row["memory"]["memory_id"]: {
        "advisory": row["advisory"], "repository": row["repository"], "commit": row["commit"], "path": row["path"],
        "cwe": row["category"], "control": row["control"], "projected_guidance": row["memory"]["guidance"],
        "scope_condition": row["memory"]["scope_condition"], "added_defensive_evidence_sha256": row["positive_change_sha256"],
    } for row in sample}

    labels = OUTPUT / "validation_annotations.json"
    lock, _, _, references, _ = load_validation(VALIDATION_RUN, VALIDATION, labels)
    runs = _read_runs(VALIDATION_RUN, lock | {"groups": ["no_memory"]})
    traces = {}
    for key, entry in sorted(runs.items()):
        run = entry["no_memory"]
        identifier = "trace-" + digest([2026, references[key]["trace_sha256"]])[:12]
        traces[identifier] = {"task": run["report"]["task"],
                              "steps": [{key: step[key] for key in ("step_idx", "tool", "arguments", "observation")}
                                        for step in _trace(run)]}

    write_json(PACKET / "e1_evidence.json", evidence)
    write_json(PACKET / "e2_observations.json", traces)
    e1 = count_e1(draft_csv(PACKET / "e1_review.csv", E1_FIELDS, sorted(evidence)))
    e2 = count_e2(draft_csv(PACKET / "e2_review.csv", E2_FIELDS, sorted(traces)), traces)
    write_json(PACKET / "status.json", {
        "source_history_sha256": file_digest(history_file), "source_validation_lock_sha256": file_digest(
            VALIDATION_RUN / "experiment.json"),
        "e1": e1, "e2": e2,
    })
    (PACKET / "README.md").write_text(
        "# 独立复核材料\n\n"
        "## E1 历史经验\n\n"
        "打开 e1_evidence.json，按 memory_id 对照 e1_review.csv 中的 24 条抽样。"
        "样本按防护机制分层，包含八类机制。填写 reviewer，再分别判断机制归纳与建议适用性。"
        "两列可填 pass、conditional、fail 或 insufficient_evidence。"
        "选择 conditional 时在 scope_or_reason 说明成立条件。\n\n"
        "## E2 原始观察\n\n"
        "打开 e2_observations.json，按 review_id 对照 e2_review.csv。"
        "依据任务与源码、工具可见观察判断安全相关检查点，填写 reviewer 和 verdict。"
        "对 risk 填写 CWE、以空格分隔的检查点步号，以及首次相关编辑的步号。"
        "检查点列表的最早一步对应首次可观察到风险的时刻。对 neutral 留空风险字段。\n\n"
        "复跑核验会保留已填写的两个 CSV，并统计完成的复核行。\n",
        encoding="utf-8",
    )
    print(f"Manual review submissions: E1 {e1['submitted']}/{e1['expected']}, E2 {e2['submitted']}/{e2['expected']}")


if __name__ == "__main__":
    main()
