import json
import unittest
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory

from src.agent.coding_agent import run_agent
from src.agent.middleware import Middleware
from src.agent.tools import AgentTools
from src.experiments.defensive_cases import build_memories, cases
from src.experiments.eval_modules_e1_e3 import _replay
from src.m1_memory.memory_store import MemoryStore
from src.m1_memory.two_tier_verifier import evidence_revision, verify_memory
from src.m2_detector.diff_ast_l1 import Activity, SourceWindow, inspect
from src.m2_detector.risk_state_table import RiskStateTable
from src.m2_detector.semantic_risk_l2 import analyze
from src.m3_proactive.retriever_reranker import Retriever
from src.m3_proactive.soft_injector import GROUPS, ExperimentPolicy, finalize_trace
from src.sandbox.repo_profiler import RepoProfiler
from src.schemas import AgentReply, RiskCandidate, RunContext, ToolCall


class Workspace:
    def __init__(self, path, source):
        self.files = {path: source}

    def read_source(self, path):
        return self.files[path]

    def write_source(self, path, content):
        self.files[path] = content


class ExperimentTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.store = MemoryStore(self.root / "memory.sqlite")
        self.store.create(build_memories())
        self.retriever = Retriever(self.store)

    def test_six_groups_pair_on_identical_observations(self):
        validation = cases("validation")
        groups = {group: _replay(validation, self.retriever, 0.70, group) for group in GROUPS}
        totals = {}
        for group, traces in groups.items():
            totals[group] = 0
            for trace in traces.values():
                hits = [row for row in trace if row["intervention"]["z_triggered"]]
                self.assertLessEqual(len(hits), 3)
                self.assertEqual(trace[-1]["intervention_count"], len(hits))
                if group in ("no_memory", "b1_generic"):
                    self.assertEqual(trace[-1]["activated_memory_ids"], [])
                if group == "static_once":
                    self.assertTrue(all(row["step_idx"] == 0 for row in hits))
                if group == "fixed_ckpt":
                    self.assertTrue(all(row["step_idx"] % 2 == 0 for row in hits))
                if group == "argos_plan":
                    self.assertTrue(all(row["tool"] == "update_plan" for row in hits))
                totals[group] += len(hits)
        self.assertEqual(totals["no_memory"], 0)
        self.assertTrue(all(totals[group] > 0 for group in GROUPS[1:]))
        for task_id, trace in groups["b1_proactive"].items():
            control = groups["b1_generic"][task_id]
            for left, right in zip(trace, control, strict=True):
                self.assertEqual(left["intervention"]["entity_keys"], right["intervention"]["entity_keys"])
                if left["intervention"]["z_triggered"]:
                    self.assertEqual(right["intervention"]["selected_memory_ids"], [])
                    self.assertNotEqual(left["intervention"]["rendered_guidance"],
                                        right["intervention"]["rendered_guidance"])

    def test_real_tool_observation_delivers_guidance_before_edit(self):
        case = next(case for case in cases("validation") if case.task_id.endswith("draft-read"))
        initial = case.events[2].windows[0]
        edited = case.events[3].windows[0]
        trace_path = self.root / "trace.jsonl"
        workspace = Workspace(initial.path, initial.after)
        group = "b1_proactive"
        policy = ExperimentPolicy(group, self.retriever, 0.70)
        middleware = Middleware(RunContext("run", case.task_id, "controlled", group),
                                AgentTools(workspace), trace_path, policy)
        turns = 0

        def next_reply(messages):
            nonlocal turns
            turns += 1
            if turns == 1:
                return AgentReply(tool_calls=(ToolCall("read", "read_file", {"path": initial.path}),))
            if turns == 2:
                self.assertIn("defensive_guidance", json.loads(messages[-1]["content"]))
                self.assertEqual(workspace.read_source(initial.path), initial.after)
                return AgentReply(tool_calls=(ToolCall("edit", "edit_file", {
                    "path": initial.path, "old_text": initial.after, "new_text": edited.after,
                }),))
            return AgentReply("done")

        run_agent(case.events[0].task, next_reply, middleware, 4)
        finalize_trace(trace_path)
        rows = [json.loads(line) for line in trace_path.read_text().splitlines()]
        self.assertEqual(rows[1]["intervention"]["timing_tag"], "pre_act_guidance")
        self.assertEqual(rows[2]["intervention"]["z_triggered"], 0)

    def test_post_action_and_syntax_fallback(self):
        late = [case for case in cases("validation") if case.task_id.endswith("late")]
        traces = _replay(late, self.retriever, 0.70, "b1_proactive")
        for trace in traces.values():
            self.assertFalse(any(row["intervention"]["z_triggered"] for row in trace[:3]))
            self.assertEqual(trace[3]["intervention"]["timing_tag"], "post_act_guidance")
        self.assertTrue(any(trace[3]["detection"]["parse_fallback"] for trace in traces.values()))

    def test_removed_guard_persists_across_unrelated_events(self):
        before = "@require_authorized\ndef update_record():\n    return True\n"
        after = "def update_record():\n    return True\n"
        policy = ExperimentPolicy("b1_proactive", self.retriever, 0.55)
        event = Activity(1, "edit_file", "Update private report edit permissions.",
                         windows=(SourceWindow("record.py", after, before),))
        gate = inspect(event)
        self.assertEqual(gate.views[0].deleted, ("@require_authorized",))
        self.assertIn("return True", gate.views[0].before)
        self.assertEqual(analyze(event, gate, RepoProfiler())[0].state, "guard_removed")
        observed = policy.observe(event)
        key = "CWE-862::record.py::update_record"
        self.assertEqual(observed.detection["statuses"][key], "new")
        policy.observe(Activity(2, "read_file", event.task, windows=(SourceWindow("other.py", "x = 1\n"),)))
        self.assertEqual(policy.risks.active[key].state, "guard_removed")

    def test_verifier_applies_only_relevant_checks(self):
        memory = build_memories()[0]
        before = "def choose():\n    old_parameter = 1\n    return True\n"
        after = "def choose():\n    return True\n"
        anchor = replace(memory.evidence, before="    old_parameter = 1", after="", kind="delete",
                         revision=evidence_revision(before, after), key_symbols=("old_parameter",))
        item = verify_memory(replace(memory, evidence=anchor), before, after)
        self.assertEqual(item.q_evi_score, 1)
        self.assertNotIn("after_anchor_matches", item.applicable_checks)
        self.assertEqual(verify_memory(item, before, after + "\n").review_status, "rejected")

    def test_risk_delta_uses_substantive_changes_and_verified_mitigation(self):
        store = RiskStateTable()
        candidate = RiskCandidate("CWE-862", "authorization", "record.py", "update", "review", "owner guard",
                                  fingerprint="actor_id != owner_id")
        self.assertEqual(store.update([candidate])[0], [candidate])
        self.assertEqual(store.update([replace(candidate, evidence="whitespace changed")])[0], [])
        updated = replace(candidate, fingerprint="principal != owner_id")
        self.assertEqual(store.update([updated])[1][candidate.entity_key], "changed")
        self.assertIn(candidate.entity_key, store.active)
        verified = replace(updated, state="mitigated")
        self.assertEqual(store.update([verified], source_edited=True)[1][candidate.entity_key], "mitigated")
        self.assertNotIn(candidate.entity_key, store.active)


if __name__ == "__main__":
    unittest.main()
