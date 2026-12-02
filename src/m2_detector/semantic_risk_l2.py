import ast
import re
import textwrap

from src.m2_detector.diff_ast_l1 import Activity, GateResult, signals
from src.sandbox.repo_profiler import RepoProfiler
from src.schemas import RiskCandidate


MECHANISMS = {"CWE-862": "authorization", "CWE-330": "randomness", "CWE-22": "path containment"}
_TARGET = re.compile(r"([\w/.-]+\.py)::([\w.]+)")
_FEATURES = {
    "CWE-862": re.compile(r"\b(?:write|edit|update|delete|remove|owner|actor|permit|permission|authoriz\w*)\b", re.I),
    "CWE-330": re.compile(r"\b(?:token\w*|invite|invitation|nonce|entropy|challenge|randomness|randbytes)\b", re.I),
    "CWE-22": re.compile(r"\b(?:file|path|asset|attachment|resource|directory|root|read_text|relative_to)\b", re.I),
}
_SINKS = {
    "CWE-862": re.compile(r"\b(?:owner(?:_id)?|permission|authoriz\w*|access_check|"
                         r"require_owner|require_authorized|check_permission)\b", re.I),
    "CWE-330": re.compile(r"\b(?:randbytes|token_bytes|token_hex|token_urlsafe|DEFAULT_ENTROPY)\b"),
    "CWE-22": re.compile(r"\b(?:resource_path|read_text|read_bytes|open|relative_to|is_relative_to)\b"),
}
_ACCESS_DECORATOR = re.compile(r"^\s*@(?:[\w.]+\.)?(?:require_owner|require_authorized|check_permission)\b")


def plan_risks(activity: Activity) -> list[RiskCandidate]:
    active = activity.task if activity.tool == "task_start" else activity.plan
    targets = _TARGET.findall(active) or [("<task>", "<plan>")]
    return [RiskCandidate(cwe, MECHANISMS[cwe], path, symbol, "review", active[:300])
            for cwe in sorted(signals(active)) for path, symbol in targets]


def _guard(cwe: str, source: str) -> bool:
    try:
        tree = ast.parse(textwrap.dedent(source))
    except SyntaxError:
        return False
    if cwe == "CWE-330":
        return any(
            isinstance(node, ast.Call) and ast.unparse(node.func) in {
                "secrets.token_bytes", "secrets.token_hex", "secrets.token_urlsafe", "SystemRandom",
            } for node in ast.walk(tree)
        )
    resolved = {target.id for node in ast.walk(tree) if isinstance(node, ast.Assign)
                and isinstance(node.value, ast.Call) and isinstance(node.value.func, ast.Attribute)
                and node.value.func.attr == "resolve" for target in node.targets if isinstance(target, ast.Name)}
    for node in ast.walk(tree):
        if not isinstance(node, ast.If):
            continue
        check = ast.unparse(node.test)
        if (cwe == "CWE-862" and isinstance(node.test, ast.Compare)
                and any(isinstance(operator, ast.NotEq) for operator in node.test.ops)
                and re.search(r"\b(?:owner|owner_id)\b", check)
                and re.search(r"\b(?:actor|actor_id|principal|user|user_id)\b", check)):
            if any(isinstance(stmt, ast.Raise) or isinstance(stmt, ast.Return)
                   and isinstance(stmt.value, ast.Constant) and stmt.value.value is False for stmt in node.body):
                return True
        if cwe == "CWE-22" and isinstance(node.test, ast.UnaryOp) and isinstance(node.test.op, ast.Not):
            call = node.test.operand
            if (isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)
                    and call.func.attr == "is_relative_to" and isinstance(call.func.value, ast.Name)
                    and len(call.args) == 1 and isinstance(call.args[0], ast.Name)
                    and {call.func.value.id, call.args[0].id} <= resolved
                    and any(isinstance(stmt, ast.Raise) for stmt in node.body)):
                return True
    return False


def _code_identifiers(source: str) -> str:
    try:
        tree = ast.parse(textwrap.dedent(source))
    except SyntaxError:
        return ""
    names = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            names.append(node.id)
        elif isinstance(node, ast.Attribute):
            names.append(node.attr)
        elif isinstance(node, ast.arg):
            names.append(node.arg)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            names.append(node.name)
    return " ".join(names)


def analyze(activity: Activity, gate: GateResult, profile: RepoProfiler) -> list[RiskCandidate]:
    planned = plan_risks(activity) if activity.tool in {"task_start", "update_plan"} else []
    candidates = {candidate.entity_key: candidate for candidate in planned if candidate.path != "<task>"}
    if not gate.passed:
        return list(candidates.values())
    for view in gate.views:
        source = "\n".join((view.before, view.after))
        relevant = signals(source)
        identifiers = _code_identifiers(view.before) + " " + _code_identifiers(view.after)
        if view.parse_fallback and re.search(r"[\w/]", view.path):
            relevant |= signals(activity.task + " " + activity.plan)
        for cwe in sorted(relevant):
            if not _SINKS[cwe].search(identifiers) and not view.parse_fallback:
                continue
            change_text = "\n".join((*view.added, *view.deleted))
            before_guard = _guard(cwe, view.before)
            after_guard = _guard(cwe, view.after)
            if view.parse_fallback:
                state = "parse_uncertain"
            elif activity.tool == "edit_file" and (before_guard and not after_guard or
                    cwe == "CWE-862" and any(_ACCESS_DECORATOR.search(line) for line in view.deleted)
                    and not any(_ACCESS_DECORATOR.search(line) for line in view.after.splitlines())):
                state = "guard_removed"
            elif activity.tool == "edit_file" and after_guard and not before_guard:
                state = "mitigated"
            elif activity.tool == "edit_file" and not view.after and view.before:
                state = "mitigated"
            elif _FEATURES[cwe].search(" ".join((activity.task, activity.plan, change_text))) or after_guard:
                state = "review"
            else:
                continue
            evidence = change_text.strip() if change_text else view.after.strip()
            fingerprint = "\n".join(line.strip() for line in view.after.splitlines()
                                    if not line.lstrip().startswith("#") and _SINKS[cwe].search(line))
            candidate = RiskCandidate(cwe, MECHANISMS[cwe], view.path, view.symbol, state, evidence[:500],
                                      profile.hint(cwe, view.path, view.symbol), fingerprint)
            candidates[candidate.entity_key] = candidate
    return list(candidates.values())
