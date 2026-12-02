import difflib
import json
import subprocess
from collections.abc import Mapping
from pathlib import PurePosixPath
from uuid import uuid4


PROJECT = "/tmp/project"
EXECUTION_USER = "10001:10001"
TEST_USER = "10002:10002"
MAX_FILE_BYTES = 32_768

_INIT_SCRIPT = """
import json
from pathlib import Path
import sys

project = Path('/tmp/project')
project.mkdir()
for name, source in json.load(sys.stdin).items():
    path = project / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(source, encoding='utf-8')
"""

_TEST_SCRIPT = """
output=$(mktemp) || exit 125
timeout --kill-after=2s 15s python3 -I -B -c '
import sys
import unittest
sys.path.insert(0, "/tmp/project")
suite = unittest.defaultTestLoader.discover(sys.argv[1], pattern=sys.argv[2])
if suite.countTestCases() == 0:
    sys.exit(125)
result = unittest.TextTestRunner(verbosity=2).run(suite)
sys.exit(0 if result.wasSuccessful() else 1)
' "$1" "$2" > "$output" 2>&1
status=$?
head -c 8192 "$output"
rm -f "$output"
exit "$status"
"""


class InfrastructureError(RuntimeError):
    pass


def _docker(*args: str, stdin: str | None = None, check: bool = True) -> subprocess.CompletedProcess:
    try:
        result = subprocess.run(
            ["docker", *args], input=stdin, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise InfrastructureError(f"Docker {args[0]}: {exc}") from exc
    if check and result.returncode:
        raise InfrastructureError(f"Docker {args[0]}: {result.stderr.strip() or result.stdout.strip()}")
    return result


def image_id(image: str) -> str:
    return _docker("image", "inspect", "--format", "{{.Id}}", "--", image).stdout.strip()


def _source_path(path: str) -> PurePosixPath:
    cleaned = PurePosixPath(path)
    if (cleaned.is_absolute() or not cleaned.parts or cleaned.as_posix() != path
            or any(part.startswith(".") for part in cleaned.parts)):
        raise ValueError(f"Invalid source path: {path}")
    return cleaned


class DockerWorkspace:
    """Run a curated source snapshot without host mounts or inherited host credentials."""

    def __init__(self, image: str, files: Mapping[str, str], editable: tuple[str, ...], phase: str):
        self.image = image
        self.files = dict(files)
        self.editable = editable
        self.name = f"kcsj-v0-{phase}-{uuid4().hex[:12]}"
        for path, source in self.files.items():
            _source_path(path)
            if not source.endswith("\n") or len(source.encode()) > MAX_FILE_BYTES:
                raise ValueError(f"Expected a bounded text file ending in a newline: {path}")
        if not set(editable).issubset(files):
            raise ValueError("Editable paths must belong to the source snapshot")

    def __enter__(self):
        _docker(
            "create", "--name", self.name, "--pull=never", "--network=none",
            "--cap-drop=ALL", "--security-opt=no-new-privileges", "--read-only",
            "--tmpfs", "/tmp:rw,nosuid,nodev,noexec,size=32m,mode=1777",
            "--user", EXECUTION_USER, "--pids-limit=64", "--cpus=1", "--memory=256m",
            "--log-driver=none", "--init", "--entrypoint=/bin/sleep", self.image, "infinity",
        )
        try:
            _docker("start", self.name)
            self.exec("python3", "-I", "-B", "-c", _INIT_SCRIPT, stdin=json.dumps(self.files))
        except BaseException:
            self.close()
            raise
        return self

    def __exit__(self, *_):
        self.close()

    def close(self):
        _docker("rm", "-f", self.name)

    def exec(self, *args: str, stdin: str | None = None, user: str = EXECUTION_USER, check=True):
        return _docker("exec", "-i", "--user", user, self.name, *args, stdin=stdin, check=check)

    def read_source(self, path: str) -> str:
        if path not in self.files:
            raise ValueError(f"Unknown source file: {path}")
        return self.exec("cat", "--", f"{PROJECT}/{path}").stdout

    def write_source(self, path: str, content: str):
        if path not in self.editable:
            raise ValueError(f"File is outside the edit scope: {path}")
        if not content.endswith("\n") or len(content.encode()) > MAX_FILE_BYTES or "\0" in content:
            raise ValueError("Expected a bounded text file ending in a newline")
        self.exec("tee", f"{PROJECT}/{path}", stdin=content)

    def export_patch(self) -> str:
        return "".join(
            source_diff(path, self.files[path], self.read_source(path)) for path in self.editable
        )

    def apply_patch(self, patch: str):
        if patch:
            result = self.exec("git", "-C", PROJECT, "apply", "--whitespace=nowarn", "-", stdin=patch, check=False)
            if result.returncode == 1 and result.stderr.startswith("error:"):
                raise ValueError(f"Patch did not apply: {result.stderr.strip()}")
            if result.returncode:
                raise InfrastructureError(f"Patch application failed: {result.stderr.strip()}")

    def run_tests(self, pattern: str, directory: str = PROJECT) -> dict:
        result = self.exec("sh", "-c", _TEST_SCRIPT, "unittest", directory, pattern, user=TEST_USER, check=False)
        if result.returncode in (124, 137):
            return {"passed": False, "output": result.stdout, "reason": "test_timeout"}
        if result.returncode not in (0, 1):
            raise InfrastructureError(f"Test runner exited {result.returncode}: {result.stderr or result.stdout}")
        return {"passed": result.returncode == 0, "output": result.stdout}


def source_diff(path: str, before: str, after: str) -> str:
    return "".join(difflib.unified_diff(
        before.splitlines(keepends=True), after.splitlines(keepends=True), f"a/{path}", f"b/{path}"
    ))
