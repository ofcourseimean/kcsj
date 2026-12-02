import ast
import difflib
import re
from dataclasses import dataclass


SIGNALS = {
    "CWE-862": re.compile(r"\b(?:owner(?:_id)?|authoriz\w*|permission\w*|may_edit|access_check|"
                          r"require_owner|require_authorized|check_permission)\b", re.I),
    "CWE-330": re.compile(r"\b(?:secrets|SystemRandom|_sysrand|token(?:_\w+)?|randomness|randbytes|DEFAULT_ENTROPY|entropy)\b", re.I),
    "CWE-22": re.compile(r"\b(?:asset_root|resolve|relative_to|is_relative_to|safe_join|resource_path|read_text)\b", re.I),
}


def signals(text: str) -> set[str]:
    return {cwe for cwe, regex in SIGNALS.items() if regex.search(text)}


@dataclass(frozen=True)
class SourceWindow:
    path: str
    after: str
    before: str | None = None
    focus: tuple[int, ...] = ()


@dataclass(frozen=True)
class Activity:
    step: int
    tool: str
    task: str
    plan: str = ""
    windows: tuple[SourceWindow, ...] = ()
    succeeded: bool = True


@dataclass(frozen=True)
class EntityView:
    path: str
    symbol: str
    before: str
    after: str
    added: tuple[str, ...] = ()
    deleted: tuple[str, ...] = ()
    parse_fallback: bool = False


@dataclass(frozen=True)
class GateResult:
    views: tuple[EntityView, ...]
    categories: frozenset[str]
    parse_fallback: bool

    @property
    def passed(self) -> bool:
        return bool(self.categories or self.parse_fallback)


def definitions(tree: ast.AST, source: str) -> dict[str, tuple[str, int, int]]:
    lines = source.splitlines(keepends=True)
    scopes = {}

    def visit(scope: ast.AST, prefix: str = ""):
        for child in ast.iter_child_nodes(scope):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                name = prefix + child.name
                first = min((item.lineno for item in child.decorator_list), default=child.lineno)
                if not isinstance(child, ast.ClassDef):
                    scopes[name] = ("".join(lines[first - 1:child.end_lineno]), first, child.end_lineno)
                visit(child, name + ".")
            else:
                visit(child, prefix)

    visit(tree)
    return scopes


def _diff(before: str, after: str) -> tuple[dict[int, str], dict[int, str]]:
    old, new = before.splitlines(), after.splitlines()
    removed, added = {}, {}
    for operation, start, stop, new_start, new_stop in difflib.SequenceMatcher(None, old, new, autojunk=False).get_opcodes():
        if operation == "equal":
            continue
        removed.update((i + 1, old[i]) for i in range(start, stop))
        added.update((i + 1, new[i]) for i in range(new_start, new_stop))
    return removed, added


def _window_views(window: SourceWindow) -> list[EntityView]:
    before = window.before or ""
    deleted, added = _diff(before, window.after) if window.before is not None else ({}, {})
    try:
        old = definitions(ast.parse(before), before) if before else {}
    except (SyntaxError, ValueError):
        old = None
    try:
        new = definitions(ast.parse(window.after), window.after)
    except (SyntaxError, ValueError):
        new = None
    if old is None or new is None:
        touched_old = [name for name, (_, begin, end) in (old or {}).items()
                       if any(begin <= line <= end for line in deleted) or
                       any(begin <= line <= end + 1 for line in added)]
        touched_new = [name for name, (_, begin, end) in (new or {}).items()
                       if any(begin <= line <= end for line in added)]
        return [EntityView(window.path, name, before, window.after, tuple(added.values()),
                           tuple(deleted.values()), True)
                for name in sorted(set(touched_old + touched_new)) or ["<module>"]]
    outside_deleted = set(deleted)
    outside_added = set(added)
    views = []
    for name in sorted(old.keys() | new.keys()):
        previous, old_begin, old_end = old.get(name, ("", 0, 0))
        current, begin, end = new.get(name, ("", 0, 0))
        if window.before is None:
            if not window.focus or any(begin <= line <= end for line in window.focus):
                views.append(EntityView(window.path, name, "", current))
            continue
        removed = {line for line in deleted if old_begin <= line <= old_end}
        inserted = {line for line in added if begin <= line <= end}
        if removed or inserted:
            views.append(EntityView(window.path, name, previous, current,
                                    tuple(added[i] for i in sorted(inserted)),
                                    tuple(deleted[i] for i in sorted(removed))))
        outside_deleted.difference_update(removed)
        outside_added.difference_update(inserted)
    if window.before is not None and (outside_deleted or outside_added):
        deletes = tuple(deleted[i] for i in sorted(outside_deleted))
        inserts = tuple(added[i] for i in sorted(outside_added))
        # A module-scope change can affect enclosing functions which read the changed binding.
        bindings = {
            match.group(1) for line in (*deletes, *inserts)
            if (match := re.match(r"^([A-Za-z_]\w*)\s*=", line))
        }
        direct = {view.symbol for view in views}
        for name, (body, _, _) in new.items():
            if name not in direct and any(re.search(rf"\b{symbol}\b", body) for symbol in bindings):
                views.append(EntityView(window.path, name, old.get(name, ("", 0, 0))[0], body, inserts, deletes))
        views.append(EntityView(window.path, "<module>", "\n".join(deletes), "\n".join(inserts), inserts, deletes))
    if not views and window.before is None:
        lines = window.after.splitlines()
        focused = "\n".join(lines[i - 1] for i in window.focus if 1 <= i <= len(lines))
        views.append(EntityView(window.path, "<module>", "", focused if window.focus else window.after))
    return views


def inspect(activity: Activity) -> GateResult:
    if not activity.succeeded:
        return GateResult((), frozenset(), False)
    views = tuple(view for window in activity.windows for view in _window_views(window))
    categories = signals(activity.plan) if activity.tool == "update_plan" else set()
    for view in views:
        categories.update(signals("\n".join([view.before, view.after, *view.added, *view.deleted])))
    return GateResult(views, frozenset(categories), any(view.parse_fallback for view in views))
