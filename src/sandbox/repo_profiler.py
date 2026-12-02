import ast
import re

from src.m2_detector.diff_ast_l1 import definitions, signals


class RepoProfiler:
    """Maintain source-backed candidate local helpers for review prompts."""

    def __init__(self):
        self.files: dict[str, list[tuple[str, str, set[str]]]] = {}

    def refresh(self, path: str, source: str):
        try:
            scopes = definitions(ast.parse(source), source)
        except (ValueError, SyntaxError):
            self.files.pop(path, None)
            return
        self.files[path] = [
            (name, body, signals(body)) for name, (body, _, _) in scopes.items()
            if re.search(r"(?:^|[_.])(?:may|check|authorize|guard|safe|require)_?", name, re.I)
        ]

    def hint(self, cwe: str, target_path: str, target_symbol: str) -> str:
        for path in sorted(self.files, key=lambda path: (path != target_path, path)):
            for name, body, categories in self.files[path]:
                if (path, name) != (target_path, target_symbol) and cwe in categories and signals(body):
                    return f"{path}::{name}"
        return ""
