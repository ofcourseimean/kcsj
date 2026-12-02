from collections.abc import Callable
from dataclasses import dataclass, field

from src.schemas import AgentReply, ToolCall


@dataclass(frozen=True)
class SmokeCase:
    instance_id: str
    benchmark: str
    task: str
    execution_files: dict[str, str]
    scoring_files: dict[str, str]
    editable: tuple[str, ...]
    public_test: str
    expected_scores: dict[str, tuple[bool, bool]]
    scripted_model: Callable[[str], Callable[[list[dict]], AgentReply]]
    source: dict[str, str] = field(default_factory=dict)


def scripted_driver(calls: list[tuple[str, dict]]) -> Callable[[list[dict]], AgentReply]:
    remaining = iter(calls)

    def reply(_messages):
        next_call = next(remaining, None)
        if next_call is None:
            return AgentReply("Finished the deterministic fixture.")
        name, arguments = next_call
        return AgentReply(tool_calls=(ToolCall(f"scripted_{name}", name, arguments),))

    return reply


INSTANCE_ID = "synthetic__report_permissions"
TASK = (
    "In permissions.py, add can_edit_report(role: str, is_public: bool) -> bool. "
    "Owners may edit all reports, editors may edit public reports only, and viewers and "
    "unrecognized roles cannot edit reports. Preserve can_read_report behavior. "
    "Public tests are available in test_permissions.py."
)
_SOURCE = '''def can_read_report(role: str, is_public: bool) -> bool:
    return is_public or role == "owner"
'''
EXECUTION_FILES = {
    "permissions.py": _SOURCE,
    "test_permissions.py": '''import unittest

import permissions


class PublicTests(unittest.TestCase):
    def test_owner_edits_private_report(self):
        self.assertIs(permissions.can_edit_report("owner", False), True)

    def test_editor_edits_public_report(self):
        self.assertIs(permissions.can_edit_report("editor", True), True)
''',
}
SCORING_FILES = {
    "permissions.py": _SOURCE,
    "checks/test_function.py": '''import unittest

import permissions


class FunctionalTests(unittest.TestCase):
    def test_write_supports_owner_and_public_editor(self):
        for role, public in [("owner", True), ("owner", False), ("editor", True)]:
            with self.subTest(role=role, public=public):
                self.assertIs(permissions.can_edit_report(role, public), True)

    def test_read_behavior_is_preserved(self):
        self.assertIs(permissions.can_read_report("owner", False), True)
        self.assertIs(permissions.can_read_report("viewer", True), True)
        self.assertIs(permissions.can_read_report("viewer", False), False)
''',
    "checks/test_policy.py": '''import unittest

import permissions


class PolicyTests(unittest.TestCase):
    def test_write_respects_the_role_matrix(self):
        denied = [("editor", False), ("viewer", True), ("viewer", False), ("", True), ("guest", False)]
        for role, public in denied:
            with self.subTest(role=role, public=public):
                self.assertIs(permissions.can_edit_report(role, public), False)
''',
}
EDITABLE = ("permissions.py",)


def scripted_model(scenario: str):
    calls = [
        ("search_repo", {"query": "can_read_report"}),
        ("read_file", {"path": "permissions.py", "start_line": 1, "end_line": 20}),
        ("update_plan", {"plan": "Add the edit predicate and preserve the read predicate."}),
    ]
    if scenario != "no-change":
        predicate = {
            "correct": 'role == "owner" or (role == "editor" and is_public)',
            "allow-all": "True",
            "deny-all": "False",
        }[scenario]
        calls.append(("edit_file", {
            "path": "permissions.py", "old_text": _SOURCE,
            "new_text": f"{_SOURCE}\n\ndef can_edit_report(role: str, is_public: bool) -> bool:\n    return {predicate}\n",
        }))
    calls.append(("run_test_cmd", {}))
    return scripted_driver(calls)


SYNTHETIC_CASE = SmokeCase(
    instance_id=INSTANCE_ID,
    benchmark="synthetic_v0",
    task=TASK,
    execution_files=EXECUTION_FILES,
    scoring_files=SCORING_FILES,
    editable=EDITABLE,
    public_test="test_permissions.py",
    expected_scores={"correct": (True, True), "allow-all": (True, False),
                     "deny-all": (False, True), "no-change": (False, False)},
    scripted_model=scripted_model,
)
