import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
from unittest.mock import patch

from src.experiments.e4_cases import executable_case, load_scheduled_tasks, stress_manifest, task_fingerprint
from src.experiments.freeze_dataset_split import load_frozen, write_json
from src.experiments.run_paired_e4 import _task_results, balanced_tasks
from src.experiments.stats_and_attribution import analyze, attribute, paired_difference, paired_pass_counts, tables


class E4Tests(unittest.TestCase):
    def test_test_cases_materialize_without_changing_the_replay_lock(self):
        replay = load_frozen(Path("data/splits/test_tasks.json"), "test")
        ordered = balanced_tasks(replay)
        self.assertEqual(len(ordered), 30)
        self.assertEqual({case.task_id.split("-")[2] for case in ordered[:3]}, {"22", "330", "862"})
        cases = [executable_case(item) for item in ordered]
        self.assertEqual(len({task_fingerprint(case) for case in cases}), 30)
        for case in cases:
            self.assertFalse(set(case.execution_files) & {"checks/test_function.py", "checks/test_policy.py"})
            for path, source in case.scoring_files.items():
                compile(source, path, "exec")

    def test_resume_retries_only_infrastructure_and_preserves_attempts(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            args = SimpleNamespace(output=root, retry_infrastructure=False)
            task, groups = {"task_id": "fixture"}, ("no_memory", "b1_proactive")
            with patch("src.experiments.run_paired_e4._attempt", side_effect=[
                {"status": "scored", "attempt_id": "a"}, {"status": "infrastructure", "attempt_id": "b"},
            ]) as worker:
                self.assertEqual(_task_results(args, {}, task, groups), ["scored", "infrastructure"])
                self.assertEqual(_task_results(args, {}, task, groups), ["scored", "infrastructure"])
                self.assertEqual(worker.call_count, 2)
            args.retry_infrastructure = True
            with patch("src.experiments.run_paired_e4._attempt", return_value={"status": "scored", "attempt_id": "c"}) as worker:
                self.assertEqual(_task_results(args, {}, task, groups), ["scored", "scored"])
                worker.assert_called_once()
            result = json.loads((root / "cases/fixture/b1_proactive/result.json").read_text())
            self.assertEqual([row["attempt_id"] for row in result["attempts"]], ["b", "c"])

    def test_bootstrap_uses_paired_differences(self):
        result = paired_difference([100, 0, 100], [0, 0, 100])
        self.assertEqual(result["n"], 3)
        self.assertAlmostEqual(result["difference"], 100 / 3)
        self.assertEqual(paired_difference([100, 0], [100, 0])["ci95"], [0, 0])
        self.assertIsNone(paired_difference([], [])["difference"])

    def test_stress_manifest_rejects_changed_fixture_hashes(self):
        with TemporaryDirectory() as temp:
            path = Path(temp) / "test_tasks.json"
            manifest = stress_manifest()
            write_json(path, manifest)
            tasks = load_scheduled_tasks(path, "test", "stress")
            self.assertEqual(len(tasks), 12)
            for item in tasks:
                self.assertFalse(set(item.case.execution_files) & {"checks/test_function.py", "checks/test_policy.py"})
            manifest["tasks"][0]["task_sha256"] = "changed"
            write_json(path, manifest)
            with self.assertRaisesRegex(ValueError, "frozen defensive holdout"):
                load_scheduled_tasks(path, "test", "stress")

    def test_exact_comparison_uses_only_discordant_pairs(self):
        result = paired_pass_counts([True, True, True, True, False], [False, False, False, True, False])
        self.assertEqual(result, {"wins": 3, "losses": 0, "ties": 2, "exact_p_two_sided": 0.25})

    def test_historical_pilot_can_summarize_pending_pairs_without_other_baselines(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            groups = ["b1_generic", "b1_proactive"]
            lock = {"protocol": "authored_defensive_historical_pilot_v1", "groups": groups, "driver": "model",
                    "model": "deepseek-flash", "memory_count": 132, "threshold": 0.7, "split": "validation",
                    "tasks": [{"task_id": "pending", "risk_entity": None, "reference_memory_ids": []}]}
            (root / "experiment.json").write_text(json.dumps(lock))
            summary, _ = analyze(root, root / "public.json")
            self.assertEqual(summary["cost_reference"], "b1_generic")
            self.assertEqual(list(summary["b1_proactive_minus_comparator_pp"]), ["b1_generic"])
            self.assertEqual(summary["live_trigger_audit"]["paired_tasks"], 0)
            self.assertIn("相对 b1_generic", tables(summary)[0])

    def test_balance_pause_stops_dispatch_and_resumes_the_interrupted_group(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            args = SimpleNamespace(output=root, retry_infrastructure=False)
            task = {"task_id": "case"}
            groups = ("no_memory", "static_once", "b1_proactive")
            pause = Event()
            attempts = [{"status": "scored", "attempt_id": "first"},
                        {"status": "quota_exhausted", "attempt_id": "quota"}]
            with patch("src.experiments.run_paired_e4._attempt", side_effect=attempts) as worker:
                self.assertEqual(_task_results(args, {}, task, groups, pause), ["scored", "quota_exhausted", "pending"])
                self.assertTrue(pause.is_set())
                self.assertEqual(worker.call_count, 2)
            with patch("src.experiments.run_paired_e4._attempt", side_effect=[
                {"status": "scored", "attempt_id": "second"}, {"status": "scored", "attempt_id": "third"},
            ]) as worker:
                self.assertEqual(_task_results(args, {}, task, groups), ["scored"] * 3)
                self.assertEqual([call.args[3] for call in worker.call_args_list], list(groups[1:]))
            first = json.loads((root / "cases/case/no_memory/result.json").read_text())
            second = json.loads((root / "cases/case/static_once/result.json").read_text())
            self.assertEqual([a["attempt_id"] for a in first["attempts"]], ["first"])
            self.assertEqual([a["attempt_id"] for a in second["attempts"]], ["quota", "second"])

    def test_resume_recovers_a_scored_worker_report_before_sending_another_request(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            args = SimpleNamespace(output=root, retry_infrastructure=True)
            task = {"task_id": "case", "task_sha256": "task-hash"}
            locked = {"model": "fixture-model"}
            variant = root / "cases/case/no_memory"
            report = variant / "attempts/complete/run/report.json"
            report.parent.mkdir(parents=True)
            report.write_text(json.dumps({"instance_id": "case", "e4_task_sha256": "task-hash",
                                          "group_name": "no_memory", "model_name": "fixture-model",
                                          "score": {"status": "scored"}}))
            with patch("src.experiments.run_paired_e4._attempt") as worker:
                self.assertEqual(_task_results(args, locked, task, ("no_memory",)), ["scored"])
                worker.assert_not_called()
            recorded = json.loads((variant / "result.json").read_text())["attempts"][0]
            self.assertEqual(recorded["attempt_id"], "complete")

    def test_trace_attribution_distinguishes_all_four_stages(self):
        task = {"risk_entity": "entity", "reference_memory_id": "memory"}
        blank = {"entity_keys": []}
        detected = {"entity_key": "entity", "state": "review"}
        retrieval = {"entity_key": "entity", "candidates": []}
        self.assertEqual(attribute(task, []), "1_risk_not_detected")
        row = {"detection": {"state_risks": [detected], "retrieval": [retrieval]}, "intervention": blank}
        self.assertEqual(attribute(task, [row]), "2_reference_experience_not_recalled")
        retrieval["candidates"] = [{"id": "memory"}]
        self.assertEqual(attribute(task, [row]), "3_no_timely_intervention")
        row["intervention"] = {"entity_keys": ["entity"], "entity_timing": {"entity": "pre_act_guidance"}}
        self.assertEqual(attribute(task, [row]), "4_guidance_delivered_contract_failed")
