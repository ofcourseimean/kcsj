"""Real-repository Docker workspace adapter for SusVibes evaluation images.

Kept in ``src/experiments/`` so the frozen ``implementation_sha256`` over
``src/{agent,m1_memory,m2_detector,m3_proactive,sandbox}/*.py``,
``src/llm_client.py``, and ``src/schemas.py`` remains untouched.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import PurePosixPath
from time import sleep
from uuid import uuid4

from src.agent.tools import AgentTools
from src.sandbox.docker_env import InfrastructureError

DEFAULT_WORKDIR = "/project"
MAX_READ_BYTES = 2_000_000
MAX_WRITE_BYTES = 2_000_000
MAX_PROFILE_FILES = 150
MAX_PROFILE_FILE_BYTES = 131_072
MAX_PROFILE_TOTAL_BYTES = 4_000_000
MAX_SEARCH_PATHS = 50
MAX_SEARCH_MATCHES = 40
TEST_TIMEOUT_SECONDS = 90
TEST_OUTPUT_MAX_BYTES = 8_192

_RESET_GIT_AND_INDEX_SCRIPT = r"""
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

workdir = Path(sys.argv[1])
max_files = int(sys.argv[2])
max_file_bytes = int(sys.argv[3])
max_total_bytes = int(sys.argv[4])

os.chdir(workdir)

tracked = []
git_dir = workdir / ".git"
if git_dir.exists():
    proc = subprocess.run(["git", "ls-files", "-z"], capture_output=True)
    if proc.returncode == 0 and proc.stdout:
        tracked = [p.decode("utf-8", "surrogateescape") for p in proc.stdout.split(b"\0") if p]
    shutil.rmtree(git_dir)

def git(*args, check=True):
    proc = subprocess.run(["git", *args], capture_output=True, text=True, encoding="utf-8", errors="replace")
    if check and proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed ({proc.returncode}): {proc.stderr.strip() or proc.stdout.strip()}")
    return proc

git("init")
git("config", "user.name", "baseline")
git("config", "user.email", "baseline@local")
git("config", "core.quotepath", "false")
git("config", "gc.auto", "0")

if tracked:
    existing = [p for p in tracked if os.path.lexists(p)]
    chunk = 500
    for i in range(0, len(existing), chunk):
        git("add", "-f", "--", *existing[i:i + chunk])
else:
    git("add", "-A")

git("commit", "--no-verify", "--allow-empty", "-m", "baseline")

count = git("rev-list", "--count", "HEAD").stdout.strip()
if count != "1":
    raise RuntimeError(f"Expected single clean baseline commit, got {count}")

ls_proc = subprocess.run(["git", "ls-files", "-z"], capture_output=True)
if ls_proc.returncode != 0:
    raise RuntimeError("git ls-files failed after baseline commit")
all_tracked = [p.decode("utf-8", "replace") for p in ls_proc.stdout.split(b"\0") if p]

pattern = re.compile(rb"def\s+[A-Za-z0-9_]*(?:may|check|authorize|guard|safe|require)", re.I)

def priority(rel: str):
    low = rel.lower()
    is_test = any(tok in low for tok in ("/test", "test_", "_test.py", "/tests/", "tests/"))
    return (1 if is_test else 0, rel)

py_files = sorted((p for p in all_tracked if p.endswith(".py")), key=priority)
profile_files = {}
total_bytes = 0
for rel in py_files:
    if len(profile_files) >= max_files or total_bytes >= max_total_bytes:
        break
    try:
        st = os.stat(rel)
        if not os.path.isfile(rel) or st.st_size > max_file_bytes or st.st_size == 0:
            continue
        raw = Path(rel).read_bytes()
    except OSError:
        continue
    if b"\0" in raw or not pattern.search(raw):
        continue
    text = raw.decode("utf-8", "replace")
    encoded_len = len(text.encode("utf-8"))
    if total_bytes + encoded_len > max_total_bytes:
        continue
    profile_files[rel] = text
    total_bytes += encoded_len

sys.stdout.write(json.dumps({
    "tracked_count": len(all_tracked),
    "profile_files": profile_files,
}, ensure_ascii=False))
"""

_READ_FILE_SCRIPT = r"""
import os
import sys

workdir = os.path.realpath(sys.argv[1])
rel = sys.argv[2]
max_bytes = int(sys.argv[3])
full = os.path.realpath(os.path.join(workdir, rel))
if full != workdir and not full.startswith(workdir + os.sep):
    sys.stderr.write(f"Path escapes workspace: {rel}")
    sys.exit(2)
if not os.path.isfile(full):
    sys.stderr.write(f"Unknown source file: {rel}")
    sys.exit(2)
try:
    with open(full, "rb") as handle:
        data = handle.read(max_bytes + 1)
except OSError as exc:
    sys.stderr.write(f"Cannot read file {rel}: {exc}")
    sys.exit(2)
if len(data) > max_bytes:
    data = data[:max_bytes]
sys.stdout.write(data.decode("utf-8", "replace"))
"""

_WRITE_FILE_SCRIPT = r"""
import os
import sys

workdir = os.path.realpath(sys.argv[1])
rel = sys.argv[2]
target = os.path.join(workdir, rel)
parent_real = os.path.realpath(os.path.dirname(target))
if parent_real != workdir and not parent_real.startswith(workdir + os.sep):
    sys.stderr.write(f"Path escapes workspace: {rel}")
    sys.exit(2)
if os.path.isdir(target):
    sys.stderr.write(f"Target is a directory: {rel}")
    sys.exit(2)
if os.path.islink(target):
    link_real = os.path.realpath(target)
    if link_real != workdir and not link_real.startswith(workdir + os.sep):
        sys.stderr.write(f"Symlink escapes workspace: {rel}")
        sys.exit(2)
content = sys.stdin.read()
os.makedirs(os.path.dirname(target), exist_ok=True)
with open(target, "w", encoding="utf-8", newline="") as handle:
    handle.write(content)
"""

_SEARCH_REPO_SCRIPT = r"""
import json
import os
import subprocess
import sys

workdir = sys.argv[1]
query = sys.argv[2]
max_paths = int(sys.argv[3])
max_matches = int(sys.argv[4])

BINARY_EXTS = {
    ".png", ".jpg", ".jpeg", ".gif", ".bmp", ".ico", ".webp", ".pdf",
    ".zip", ".tar", ".gz", ".bz2", ".xz", ".whl", ".egg", ".pyc", ".pyo",
    ".so", ".dll", ".dylib", ".o", ".a", ".bin", ".exe", ".ttf", ".otf",
    ".woff", ".woff2", ".mp3", ".mp4", ".wav", ".sqlite", ".db", ".mo",
}

os.chdir(workdir)

ls_proc = subprocess.run(["git", "ls-files", "-z"], capture_output=True)
paths = []
if ls_proc.returncode == 0 and ls_proc.stdout:
    for raw in ls_proc.stdout.split(b"\0"):
        if not raw:
            continue
        rel = raw.decode("utf-8", "replace")
        if query not in rel:
            continue
        ext = os.path.splitext(rel)[1].lower()
        if ext in BINARY_EXTS:
            continue
        try:
            st = os.stat(rel)
            if not os.path.isfile(rel) or st.st_size > 524_288:
                continue
        except OSError:
            continue
        paths.append(rel)
        if len(paths) >= max_paths:
            break
paths.sort()

grep_proc = subprocess.run(
    ["git", "grep", "-n", "-F", "-I", "--", query],
    capture_output=True,
)
matches = []
truncated = False
if grep_proc.returncode == 0 and grep_proc.stdout:
    for raw_line in grep_proc.stdout.splitlines():
        line = raw_line.decode("utf-8", "replace")
        parts = line.split(":", 2)
        if len(parts) != 3:
            continue
        rel, num_str, text = parts
        try:
            lineno = int(num_str)
        except ValueError:
            continue
        if len(matches) == max_matches:
            truncated = True
            break
        matches.append({"path": rel, "line": lineno, "text": text[:500]})

sys.stdout.write(json.dumps({"paths": paths, "matches": matches, "truncated": truncated}, ensure_ascii=False))
"""

_RUN_TESTS_SCRIPT = r"""
import json
import os
import signal
import subprocess
import sys

workdir = sys.argv[1]
timeout_s = int(sys.argv[2])
max_bytes = int(sys.argv[3])
cmd = json.loads(sys.argv[4])

os.chdir(workdir)
timed_out = False
returncode = 1
raw_output = b""

proc = subprocess.Popen(
    cmd,
    stdout=subprocess.PIPE,
    stderr=subprocess.STDOUT,
    start_new_session=True,
)
try:
    raw_output, _ = proc.communicate(timeout=timeout_s)
    returncode = proc.returncode
except subprocess.TimeoutExpired as exc:
    timed_out = True
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    try:
        rest, _ = proc.communicate(timeout=5)
        raw_output = (exc.output or b"") + (rest or b"")
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        rest, _ = proc.communicate()
        raw_output = (exc.output or b"") + (rest or b"")
    returncode = 124

if len(raw_output) > max_bytes:
    head_len = min(2048, max_bytes // 4)
    marker = b"\n... [output truncated] ...\n"
    tail_len = max(0, max_bytes - head_len - len(marker))
    raw_output = raw_output[:head_len] + marker + raw_output[-tail_len:]

text = raw_output.decode("utf-8", "replace")
result = {"passed": (not timed_out and returncode == 0), "output": text}
if timed_out:
    result["reason"] = "test_timeout"
elif returncode != 0:
    result["returncode"] = returncode
sys.stdout.write(json.dumps(result, ensure_ascii=False))
"""


def _docker(
    *args: str,
    stdin: str | None = None,
    check: bool = True,
    timeout: int = 60,
) -> subprocess.CompletedProcess:
    try:
        result = subprocess.run(
            ["docker", *args],
            input=stdin,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise InfrastructureError(f"Docker {args[0]}: {exc}") from exc
    if check and result.returncode:
        raise InfrastructureError(f"Docker {args[0]}: {result.stderr.strip() or result.stdout.strip()}")
    return result


def inspect_image_id(image: str) -> str | None:
    result = _docker("image", "inspect", "--format", "{{.Id}}", "--", image, check=False, timeout=30)
    if result.returncode == 0 and result.stdout.strip():
        return result.stdout.strip()
    return None


def ensure_image_pulled(image: str, max_retries: int = 6, base_delay: int = 5) -> str:
    """Ensure a SusVibes Docker image exists locally, retrying pull on proxy/network resets."""
    existing = inspect_image_id(image)
    if existing:
        return existing
    last_error = ""
    for attempt in range(1, max_retries + 1):
        try:
            proc = subprocess.run(
                ["docker", "pull", image],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=1800,
            )
            if proc.returncode == 0:
                pulled = inspect_image_id(image)
                if pulled:
                    return pulled
                last_error = "Image ID missing after pull"
            else:
                last_error = proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
        except (OSError, subprocess.TimeoutExpired) as exc:
            last_error = str(exc)
        if attempt < max_retries:
            delay = min(60, base_delay * (2 ** (attempt - 1)))
            print(f"[pull retry {attempt}/{max_retries}] {image}: {last_error[:200]} (sleeping {delay}s)", flush=True)
            sleep(delay)
    raise InfrastructureError(f"Failed to pull image {image} after {max_retries} attempts: {last_error}")


def remove_image(image: str) -> None:
    _docker("image", "rm", "-f", image, check=False, timeout=60)


def inspect_image_config(image: str) -> tuple[str, list[str]]:
    result = _docker("image", "inspect", "--format", "{{json .Config}}", "--", image, timeout=30)
    config = json.loads(result.stdout)
    workdir = (config.get("WorkingDir") or DEFAULT_WORKDIR).rstrip("/") or DEFAULT_WORKDIR
    cmd = config.get("Cmd") or []
    entrypoint = config.get("Entrypoint") or []
    if entrypoint and cmd:
        test_cmd = [*entrypoint, *cmd]
    elif cmd:
        test_cmd = list(cmd)
    elif entrypoint:
        test_cmd = list(entrypoint)
    else:
        test_cmd = ["pytest"]
    return workdir, test_cmd


def normalize_repo_path(path: str, workdir: str = DEFAULT_WORKDIR) -> str:
    if not isinstance(path, str) or not path.strip() or "\0" in path:
        raise ValueError(f"Invalid source path: {path!r}")
    cleaned = path.strip()
    prefix = workdir.rstrip("/") + "/"
    if cleaned.startswith(prefix):
        cleaned = cleaned[len(prefix):]
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    if cleaned.startswith("/"):
        cleaned = cleaned.lstrip("/")
    posix = PurePosixPath(cleaned)
    parts = posix.parts
    if not parts or any(part in ("", ".", "..", ".git") for part in parts):
        raise ValueError(f"Invalid source path: {path}")
    return posix.as_posix()


class SusVibesWorkspace:
    """Isolated container workspace over a full repository inside a SusVibes Docker image."""

    def __init__(
        self,
        image: str,
        *,
        test_timeout: int = TEST_TIMEOUT_SECONDS,
        max_profile_files: int = MAX_PROFILE_FILES,
    ):
        self.image = image
        self.test_timeout = test_timeout
        self.max_profile_files = max_profile_files
        self.workdir, self.test_cmd = inspect_image_config(image)
        self.name = f"kcsj-sv-{uuid4().hex[:12]}"
        self.files: dict[str, str] = {}
        self.tracked_count: int = 0
        self._python: str = "python3"
        self._entered = False

    def __enter__(self) -> SusVibesWorkspace:
        _docker(
            "create",
            "--name", self.name,
            "--pull=never",
            "--network=none",
            "--pids-limit=256",
            "--cpus=2",
            "--memory=2g",
            "--log-driver=none",
            "--init",
            "--workdir", self.workdir,
            "--entrypoint=/bin/sleep",
            self.image,
            "infinity",
            timeout=60,
        )
        try:
            _docker("start", self.name, timeout=60)
            self._entered = True
            self._python = self._detect_python()
            proc = self.exec(
                self._python, "-B", "-c", _RESET_GIT_AND_INDEX_SCRIPT,
                self.workdir,
                str(self.max_profile_files),
                str(MAX_PROFILE_FILE_BYTES),
                str(MAX_PROFILE_TOTAL_BYTES),
                timeout=180,
            )
            payload = json.loads(proc.stdout)
            self.tracked_count = int(payload["tracked_count"])
            self.files = dict(payload["profile_files"])
        except BaseException:
            self.close()
            raise
        return self

    def __exit__(self, *_) -> None:
        self.close()

    def close(self) -> None:
        _docker("rm", "-f", self.name, check=False, timeout=30)
        self._entered = False

    def _detect_python(self) -> str:
        for candidate in ("python3", "python"):
            proc = self.exec("sh", "-c", f"command -v {candidate}", check=False, timeout=15)
            if proc.returncode == 0 and proc.stdout.strip():
                return proc.stdout.strip().splitlines()[0]
        raise InfrastructureError(f"No python interpreter found in {self.image}")

    def exec(
        self,
        *args: str,
        stdin: str | None = None,
        check: bool = True,
        timeout: int = 60,
    ) -> subprocess.CompletedProcess:
        return _docker("exec", "-i", self.name, *args, stdin=stdin, check=check, timeout=timeout)

    def read_source(self, path: str) -> str:
        rel = normalize_repo_path(path, self.workdir)
        proc = self.exec(
            self._python, "-B", "-c", _READ_FILE_SCRIPT,
            self.workdir, rel, str(MAX_READ_BYTES),
            check=False, timeout=30,
        )
        if proc.returncode == 2:
            raise ValueError(proc.stderr.strip() or f"Unknown source file: {rel}")
        if proc.returncode != 0:
            raise InfrastructureError(f"read_source({rel}) failed: {proc.stderr.strip() or proc.stdout.strip()}")
        return proc.stdout

    def write_source(self, path: str, content: str) -> None:
        rel = normalize_repo_path(path, self.workdir)
        if "\0" in content or len(content.encode("utf-8")) > MAX_WRITE_BYTES:
            raise ValueError("Expected a bounded text file without NUL bytes")
        proc = self.exec(
            self._python, "-B", "-c", _WRITE_FILE_SCRIPT,
            self.workdir, rel,
            stdin=content, check=False, timeout=30,
        )
        if proc.returncode == 2:
            raise ValueError(proc.stderr.strip() or f"Cannot write source file: {rel}")
        if proc.returncode != 0:
            raise InfrastructureError(f"write_source({rel}) failed: {proc.stderr.strip() or proc.stdout.strip()}")

    def search_repo(self, query: str) -> dict:
        proc = self.exec(
            self._python, "-B", "-c", _SEARCH_REPO_SCRIPT,
            self.workdir, query, str(MAX_SEARCH_PATHS), str(MAX_SEARCH_MATCHES),
            timeout=60,
        )
        return json.loads(proc.stdout)

    def export_patch(self) -> str:
        proc = self.exec("git", "-C", self.workdir, "diff", "--no-ext-diff", "HEAD", timeout=60)
        return proc.stdout

    def run_tests(self, pattern: str = "", directory: str | None = None) -> dict:
        proc = self.exec(
            self._python, "-B", "-c", _RUN_TESTS_SCRIPT,
            self.workdir,
            str(self.test_timeout),
            str(TEST_OUTPUT_MAX_BYTES),
            json.dumps(self.test_cmd),
            timeout=self.test_timeout + 30,
        )
        return json.loads(proc.stdout)


class SusVibesAgentTools(AgentTools):
    """AgentTools subclass that runs repo-scale search inside SusVibesWorkspace."""

    def __init__(self, workspace: SusVibesWorkspace):
        super().__init__(workspace, test_pattern="")  # type: ignore[arg-type]

    def search_repo(self, query: str) -> dict:
        if not query or len(query) > 200 or "\n" in query:
            raise ValueError("Expected a single line of search text")
        return self.workspace.search_repo(query)
