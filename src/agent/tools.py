from src.sandbox.docker_env import DockerWorkspace, source_diff


_DEFINITIONS = {
    "update_plan": ("Record the proposed implementation steps.", {"plan": "string"}),
    "search_repo": ("Find a literal string in file paths and source lines.", {"query": "string"}),
    "read_file": ("Read up to 200 lines. Supply just the path for the start of a short file. "
                  "Optional start_line and end_line select a 1-based inclusive range. "
                  "Copy exact text for edit_file from the source field.", {
        "path": "string", "start_line": "integer", "end_line": "integer",
    }),
    "edit_file": ("Replace a unique exact block in an editable file. Copy old_text from read_file's "
                  "source field. To append a function, replace the exact existing source with that "
                  "same source followed by the new function.", {
        "path": "string", "old_text": "string", "new_text": "string",
    }),
    "run_test_cmd": ("Run the task's bundled public unit tests.", {}),
}
_OPTIONAL_ARGS = {"read_file": {"start_line", "end_line"}}

TOOL_SPECS = [
    {"type": "function", "function": {
        "name": name, "description": description, "parameters": {
            "type": "object", "properties": {k: {"type": t} for k, t in properties.items()},
            "required": [key for key in properties if key not in _OPTIONAL_ARGS.get(name, ())],
            "additionalProperties": False,
        },
    }}
    for name, (description, properties) in _DEFINITIONS.items()
]


class AgentTools:
    def __init__(self, workspace: DockerWorkspace, test_pattern: str = "test_permissions.py"):
        self.workspace = workspace
        self.test_pattern = test_pattern
        self.plan = ""
        self.last_edit: tuple[str, str, str] | None = None

    def call(self, name: str, arguments: dict) -> dict:
        if name not in _DEFINITIONS:
            raise ValueError(f"Unknown tool: {name}")
        properties = _DEFINITIONS[name][1]
        argument_types = {"string": str, "integer": int}
        required = properties.keys() - _OPTIONAL_ARGS.get(name, set())
        if not required <= arguments.keys() <= properties.keys() or any(
            type(value) is not argument_types[properties[key]] for key, value in arguments.items()
        ):
            raise ValueError(f"Invalid arguments for {name}")
        return getattr(self, name)(**arguments)

    def update_plan(self, plan: str) -> dict:
        if not plan.strip() or len(plan) > 4_000:
            raise ValueError("Expected a non-empty plan of at most 4000 characters")
        self.plan = plan
        return {"plan": plan}

    def search_repo(self, query: str) -> dict:
        if not query or len(query) > 200 or "\n" in query:
            raise ValueError("Expected a single line of search text")
        paths = sorted(path for path in self.workspace.files if query in path)
        matches = []
        for path in sorted(self.workspace.files):
            for number, line in enumerate(self.workspace.read_source(path).splitlines(), start=1):
                if query in line:
                    if len(matches) == 40:
                        return {"paths": paths, "matches": matches, "truncated": True}
                    matches.append({"path": path, "line": number, "text": line[:500]})
        return {"paths": paths, "matches": matches, "truncated": False}

    def read_file(self, path: str, start_line: int = 1, end_line: int | None = None) -> dict:
        if end_line is None:
            end_line = start_line + 199
        if start_line < 1 or end_line < start_line or end_line - start_line >= 200:
            raise ValueError("Specify a positive line range with at most 200 lines")
        lines = self.workspace.read_source(path).splitlines(keepends=True)
        selected = lines[start_line - 1:end_line]
        numbered = "".join(f"{index}: {line}" for index, line in enumerate(selected, start=start_line))
        return {"path": path, "total_lines": len(lines), "numbered": numbered, "source": "".join(selected)}

    def edit_file(self, path: str, old_text: str, new_text: str) -> dict:
        self.last_edit = None
        before = self.workspace.read_source(path)
        location = before.find(old_text) if old_text else -1
        if location == -1 or before.find(old_text, location + 1) != -1:
            raise ValueError("The old block must occur exactly once. Copy it from read_file's source field.")
        after = before.replace(old_text, new_text, 1)
        if before == after:
            raise ValueError("The replacement is identical to the old block. Find the lines that need changing.")
        self.workspace.write_source(path, after)
        self.last_edit = (path, before, after)
        return {"path": path, "diff": source_diff(path, before, after)}

    def run_test_cmd(self) -> dict:
        return self.workspace.run_tests(self.test_pattern)
