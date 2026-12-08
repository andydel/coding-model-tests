"""File-only tools on the host. Test processes run in fresh Docker containers."""

import difflib
import io
import json
import os
import re
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import uuid
import xml.etree.ElementTree as ET
import threading


class SandboxError(Exception):
    pass


def tool(name, description, **fields):
    return dict(name=name, description=description, parameters={
        "type": "object", "properties": {field: {"type": kind} for field, kind in fields.items()},
        "required": list(fields), "additionalProperties": False,
    })


TOOLS = [
    tool("list_files", "List starter files and application files."),
    tool("read_file", "Read a visible file.", path="string"),
    tool("write_file", "Create or replace a Python file inside app/.", path="string", content="string"),
    tool("smoke_test", "Run python -m pytest public/test_smoke.py against a fresh database."),
    tool("submit", "Submit the current application files and briefly explain the approach.", summary="string"),
]
SCHEMAS = {entry["name"]: entry["parameters"]["properties"] for entry in TOOLS}
MAX_FILE = 48_000
MAX_OUTPUT = 6_000
MARKER = "__BENCHMARK_JUNIT__"
BOOTSTRAP = """
import os, sys, tarfile
from pathlib import Path
with tarfile.open(fileobj=sys.stdin.buffer, mode="r|*") as archive:
    archive.extractall(".", filter="data")
if os.getuid() == 0:
    os.setgroups([])
    os.setgid(65534)
    os.setuid(65534)
os.execv(sys.executable, [sys.executable, "_run_tests.py", sys.argv[1]])
"""
TEST_BOOTSTRAP = """
from pathlib import Path
import sys

import pytest

result = Path("/tmp") / ("benchmark-" + str(__import__("os").getpid()) + ".xml")
code = pytest.main(["-q", "-p", "no:cacheprovider", "--junitxml=" + str(result), sys.argv[1]])
if result.exists():
    print("__BENCHMARK_JUNIT__" + result.read_bytes().hex())
    result.unlink()
raise SystemExit(code)
"""


def files_under(root):
    return {path.relative_to(root).as_posix(): path.read_text()
            for path in sorted(root.rglob("*"))
            if path.is_file() and "__pycache__" not in path.parts}


def archive_bytes(files):
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w") as archive:
        for name, text in files.items():
            contents = text.encode()
            entry = tarfile.TarInfo(name)
            entry.size = len(contents)
            entry.mode = 0o444
            archive.addfile(entry, io.BytesIO(contents))
    return output.getvalue()


def docker_available(image):
    try:
        result = subprocess.run(
            ["docker", "image", "inspect", image], stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, timeout=5, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0


def docker_test(files, target, image, timeout):
    name = "coding-benchmark-" + uuid.uuid4().hex
    command = [
        "docker", "run", "--rm", "--name", name, "--pull=never", "--network=none",
        "--read-only", "--tmpfs", "/sandbox:rw,nosuid,nodev,size=16m,mode=755",
        "--tmpfs", "/tmp:rw,noexec,nosuid,nodev,size=32m", "--cpus=1",
        "--memory=384m", "--memory-swap=384m", "--pids-limit=64", "--log-driver=none",
        "--cap-drop=ALL", "--cap-add=SETUID", "--cap-add=SETGID", "--security-opt=no-new-privileges",
        "--workdir=/sandbox", "-e", "PYTHONDONTWRITEBYTECODE=1",
        "-e", "PYTEST_DISABLE_PLUGIN_AUTOLOAD=1", "-e", "HOME=/tmp",
        "-i", image, "python", "-c", BOOTSTRAP, target,
    ]
    payload = archive_bytes(files)
    try:
        return bounded_process(command, timeout, payload=payload)
    finally:
        try:
            subprocess.run(["docker", "rm", "-f", name], stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=3, check=False)
        except (OSError, subprocess.TimeoutExpired):
            pass


def bounded_process(command, timeout, payload=None, **kwargs):
    # Limit retained output and stop a continuously noisy process.
    with tempfile.TemporaryFile() as source:
        if payload:
            source.write(payload)
            source.seek(0)
        try:
            process = subprocess.Popen(command, stdin=source, stdout=subprocess.PIPE,
                                       stderr=subprocess.STDOUT, **kwargs)
        except OSError:
            raise SandboxError("test_process_unavailable") from None
        output = bytearray()

        def collect():
            with process.stdout:
                for chunk in iter(lambda: process.stdout.read1(8192), b""):
                    output.extend(chunk)
                    if len(output) > 524_288:
                        process.kill()
                        break

        reader = threading.Thread(target=collect, daemon=True)
        reader.start()
        try:
            code = process.wait(timeout)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
            raise SandboxError("test_timeout") from None
        finally:
            reader.join(1)
        if len(output) > 524_288:
            raise SandboxError("test_output_limit")
        return code, output.decode(errors="replace")


def trusted_test(files, target, timeout):
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        for name, contents in files.items():
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(contents)
        env = {"PATH": os.defpath, "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1", "PYTHONDONTWRITEBYTECODE": "1"}
        return bounded_process([sys.executable, "_run_tests.py", target], timeout, cwd=root, env=env)


def test_results(code, output):
    lines = output.splitlines()
    report = next((line.removeprefix(MARKER) for line in reversed(lines) if line.startswith(MARKER)), "")
    log = "\n".join(line for line in lines if not line.startswith(MARKER))[-MAX_OUTPUT:]
    counts = dict(passed=0, failed=0, errors=0, skipped=0)
    tests = []
    if not report or code not in {0, 1, 2, 5}:
        return dict(status="infrastructure_error", counts=None, tests=tests, output=log, exit_code=code)
    try:
        tree = ET.fromstring(bytes.fromhex(report))
    except (ValueError, ET.ParseError):
        return dict(status="infrastructure_error", counts=None, tests=tests, output=log, exit_code=code)
    for case in tree.iter("testcase"):
        state = next((result for tag, result in
                      [("error", "errors"), ("failure", "failed"), ("skipped", "skipped")]
                      if case.find(tag) is not None), "passed")
        counts[state] += 1
        tests.append(dict(name=f"{case.get('classname')}.{case.get('name')}", outcome=state))
    return dict(status="complete", counts=counts, tests=tests, output=log, exit_code=code)


class CodingWorkspace:
    def __init__(self, root, image, trusted=False):
        self.root = root
        self.starter = files_under(root / "starter")
        self.files = dict(self.starter)
        self.image = image
        self.trusted = trusted
        self.summary = None

    def execute(self, hidden, timeout):
        files = dict(self.starter)
        files.update({name: content for name, content in self.files.items() if name.startswith("app/")})
        files["_run_tests.py"] = TEST_BOOTSTRAP
        if hidden:
            for name in ("seed.sql", "test_orders.py"):
                files[f"grading/{name}"] = (self.root / "grading" / name).read_text()
        target = "grading/test_orders.py" if hidden else "public/test_smoke.py"
        if self.trusted:
            from .fake import submission

            approved = [self.starter["app/main.py"]]
            approved.extend(submission(self.root, scenario) for scenario in ("working", "broken_join", "broken_tie"))
            extras = set(self.files) - set(self.starter)
            if extras or self.files["app/__init__.py"] != self.starter["app/__init__.py"] or self.files["app/main.py"] not in approved:
                raise SandboxError("untrusted_submission")
            code, output = trusted_test(files, target, timeout)
        else:
            code, output = docker_test(files, target, self.image, timeout)
        return test_results(code, output)

    def use(self, name, args, timeout):
        fields = SCHEMAS.get(name)
        if fields is None or not isinstance(args, dict) or set(args) != set(fields):
            return "Error: unknown tool or invalid arguments."
        if not all(isinstance(value, str) for value in args.values()):
            return "Error: all arguments must be strings."
        if name == "list_files":
            return "\n".join(sorted(self.files))
        if name == "read_file":
            return self.files.get(args["path"], "Error: file not found.")[:MAX_OUTPUT]
        if name == "write_file":
            path = args["path"]
            if not re.fullmatch(r"app/(?:[A-Za-z_][A-Za-z0-9_]*/)*[A-Za-z_][A-Za-z0-9_]*\.py", path):
                return "Error: edits are limited to Python files in app/."
            if len(path) > 160 or len(args["content"].encode()) > MAX_FILE:
                return "Error: path or file exceeds the size limit."
            if any(name.startswith(path + "/") or path.startswith(name + "/") for name in self.files):
                return "Error: path conflicts with an existing file or directory."
            self.files[path] = args["content"]
            return "File saved."
        if name == "submit":
            self.summary = args["summary"][:MAX_OUTPUT]
            return "Submission recorded."
        try:
            result = self.execute(False, timeout)
            return json.dumps(dict(status=result["status"], counts=result["counts"],
                                   output=result["output"]))[:MAX_OUTPUT]
        except SandboxError as exc:
            return f"Test infrastructure error: {exc}"

    def patch(self):
        parts = []
        for name, after in sorted(self.files.items()):
            before = self.starter.get(name, "")
            if before != after:
                # Preserve missing final newlines in the unified diff.
                for line in difflib.unified_diff(
                    before.splitlines(keepends=True), after.splitlines(keepends=True),
                    fromfile=f"a/{name}" if name in self.starter else "/dev/null", tofile=f"b/{name}",
                ):
                    parts.append(line if line.endswith("\n") else line + "\n\\ No newline at end of file\n")
        return "".join(parts)
