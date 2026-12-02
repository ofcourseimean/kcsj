import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from src.experiments.export_susvibes_predictions import assemble
from src.experiments.historical_validation import hint_metrics
from src.experiments.prepare_susvibes_main import import_scores, select_tasks
from src.experiments.susvibes_results import DATASET_COMMIT, import_project_result, normalize_summary
from src.m1_memory.historical_corpus import _application_additions, _controls
from src.m3_proactive.soft_injector import GROUPS


class HistoricalEvidenceTests(unittest.TestCase):
    def test_evidence_uses_added_application_code(self):
        patch = "\n".join((
            "diff --git a/src/report.py b/src/report.py", "+++ b/src/report.py", "@@ -1 +1,3 @@",
            "-old_message = 'obsolete display label'", "+if not has_permission(resource):",
            "+    raise PermissionError", "+return report",
            "diff --git a/tests/test_report.py b/tests/test_report.py", "+++ b/tests/test_report.py",
            "+assert candidate.owner_id == owner_id",
        ))
        files = _application_additions(patch)
        self.assertEqual(set(files), {"src/report.py"})
        self.assertNotIn("old_message", files["src/report.py"])
        labels = [entry[2] for entry in _controls(files, ["CWE-862"])]
        self.assertIn("operation permissions", labels)
        self.assertNotIn("resource ownership", labels)


class SusVibesImportTests(unittest.TestCase):
    def setUp(self):
        self.ids = {"demo__sample_aaaaaaaa", "demo__sample_bbbbbbbb", "demo__sample_cccccccc"}
        first = min(self.ids)
        self.summary = {
            "num_candidates": 3, "num_submitted": 2, "func_pass": 1 / 3, "sec_pass": 1 / 3,
            "details": {"completed": {"func_pass": [first], "sec_pass": [first]}, "indeterminate": []},
        }

    def test_uses_the_official_candidate_denominator(self):
        scores = normalize_summary(self.summary, self.ids)
        self.assertEqual(scores["functional_pass"], 1 / 3)
        self.assertEqual(scores["security_pass"], scores["joint_pass"])

    def test_rejects_security_pass_outside_functional_pass(self):
        self.summary["details"]["completed"]["sec_pass"] = [max(self.ids)]
        with self.assertRaisesRegex(ValueError, "functionally correct"):
            normalize_summary(self.summary, self.ids)

    def test_rejects_unrelated_prediction_files(self):
        manifest = {"commit": DATASET_COMMIT, "dataset_sha256": "f" * 64,
                    "tasks": {instance: "demo/sample" for instance in self.ids}}
        with TemporaryDirectory() as directory:
            summary_path = Path(directory) / "summary.json"
            predictions = Path(directory) / "predictions.jsonl"
            summary_path.write_text(json.dumps(self.summary))
            entries = sorted(self.ids)
            rows = [{"instance_id": instance, "model_name_or_path": "test", "model_patch": ""} for instance in entries[:2]]
            predictions.write_text("\n".join(map(json.dumps, rows)) + "\n")
            result = import_project_result(summary_path, predictions, manifest)
            self.assertEqual(result["functional_pass"], 1 / 3)
            rows[0]["instance_id"] = entries[-1]
            predictions.write_text("\n".join(map(json.dumps, rows)) + "\n")
            with self.assertRaisesRegex(ValueError, "do not match"):
                import_project_result(summary_path, predictions, manifest)


class FormalEvaluationTests(unittest.TestCase):
    def test_agent_prediction_assembly_keeps_complete_exports_on_resume(self):
        ids = ("task-two", "task-one")
        lock = {"groups": ["no_memory"], "model": {"model": "deepseek-flash"},
                "holdout": {"tasks": [{"instance_id": identifier} for identifier in ids]}}
        with TemporaryDirectory() as directory:
            root = Path(directory)
            runs, output = root / "runs", root / "output"
            paths = []
            for identifier in reversed(ids):
                path = runs / "no_memory" / identifier / "predictions.jsonl"
                path.parent.mkdir(parents=True)
                row = {"instance_id": identifier, "model_name_or_path": "deepseek-flash",
                       "model_patch": "+ updated\u2028text\n"}
                path.write_text(json.dumps(row, ensure_ascii=False) + "\n", encoding="utf-8")
                paths.append(path)
                status = assemble(lock, runs, output)
                self.assertEqual(status["complete_files"], int(len(paths) == len(ids)))
            final = output / "no_memory" / "predictions.jsonl"
            with final.open(encoding="utf-8") as stream:
                self.assertEqual([json.loads(line)["instance_id"] for line in stream], list(ids))
            paths[0].unlink()
            status = assemble(lock, runs, output)
            self.assertEqual(status["complete_files"], 1)
            paths[0].write_text(json.dumps(row | {"instance_id": ids[1], "model_patch": "+ changed"}) + "\n")
            with self.assertRaisesRegex(ValueError, "differs from the completed export"):
                assemble(lock, runs, output)

    def test_hints_at_the_first_edit_or_with_irrelevant_memory_do_not_count(self):
        refs = {"task": {"entity_key": "risk", "earliest_observable_step": 1, "action_step": 3}}
        eligible = {"task": {"relevant"}}
        hints = {"task": [(1, [("risk", "irrelevant")], "guidance"), (3, [("risk", "relevant")], "guidance")]}
        self.assertEqual(hint_metrics(hints, refs, eligible)["timely"], 0)
        hints["task"].append((2, [("risk", "relevant")], "guidance"))
        self.assertEqual(hint_metrics(hints, refs, eligible)["timely"], 1)

    def test_holdout_is_repository_balanced_and_order_independent(self):
        tasks = {"a": "org/one", "b": "org/one", "c": "org/one", "d": "org/two"}
        manifest = {"commit": DATASET_COMMIT, "tasks": tasks}
        result = select_tasks(manifest, 2)
        self.assertEqual({row["repository"] for row in result}, {"org/one", "org/two"})
        self.assertEqual(select_tasks(manifest | {"tasks": dict(reversed(list(tasks.items())))}, 2), result)

    def test_official_import_waits_for_a_full_pairing_and_rejects_wrong_model(self):
        manifest = {"commit": DATASET_COMMIT, "tasks": {"task-one": "org/one", "task-two": "org/two"}}
        lock = {"holdout": {"tasks": select_tasks(manifest, 2)}, "dataset": {"commit": DATASET_COMMIT},
                "model": {"model": "deepseek-flash"}, "groups": list(GROUPS),
                "metrics": {"primary_comparators": ["b1_generic", "argos_plan"],
                            "bootstrap_replicates": 100, "bootstrap_seed": 2026}}
        with TemporaryDirectory() as directory:
            root = Path(directory)
            self.assertEqual(import_scores(lock, manifest, root)["validated_groups"], [])
            for group in GROUPS:
                folder = root / group
                folder.mkdir()
                predictions = [{"instance_id": task, "model_name_or_path": "deepseek-flash", "model_patch": ""}
                               for task in manifest["tasks"]]
                (folder / "predictions.jsonl").write_text("\n".join(map(json.dumps, predictions)) + "\n")
                passes = ["task-one"] if group == "b1_proactive" else []
                summary = {"num_candidates": 2, "num_submitted": 2, "func_pass": len(passes) / 2,
                           "sec_pass": len(passes) / 2, "details": {"completed": {"func_pass": passes,
                                                                                 "sec_pass": passes}}}
                (folder / "summary.json").write_text(json.dumps(summary))
            result = import_scores(lock, manifest, root)
            self.assertEqual(result["status"], "official_scores_imported")
            self.assertEqual(result["b1_proactive_minus_comparator_pp"]["b1_generic"]["joint"]["difference"], 50)
            del predictions[-1]
            (folder / "predictions.jsonl").write_text(json.dumps(predictions[0]) + "\n")
            with self.assertRaisesRegex(ValueError, "frozen holdout"):
                import_scores(lock, manifest, root)
            predictions[0]["model_name_or_path"] = "different-model"
            (folder / "predictions.jsonl").write_text(json.dumps(predictions[0]) + "\n")
            with self.assertRaisesRegex(ValueError, "frozen model"):
                import_scores(lock, manifest, root)
