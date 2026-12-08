from dataclasses import asdict
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from time import monotonic, sleep

from .config import CLI_PROVIDERS, LIMITS
from .fake import Fake
from .providers import ProviderError, Reply, cli_chat
from .sandbox import CodingWorkspace, MAX_OUTPUT, SandboxError, TOOLS, docker_available

ROOT = Path(__file__).resolve().parent
EXERCISES = ("coding", "architecture")
SECRET_ENV_NAMES = set()
TRUNCATED = {"length", "max_tokens", "model_context_window_exceeded"}
CODING_INSTRUCTIONS = (
    "Use the provided tools. Only Python files under app/ may be edited. "
    "The FastAPI entry point is app.main:app. Set BENCHMARK_DB to inject a SQLite database. "
    "Call submit to finish. Limits: {candidate_calls} logical candidate calls, "
    "{tool_calls} tool calls and {wall_seconds} seconds elapsed. Tool responses are capped at "
    "{output} characters. Use smoke_test for the public pytest command. "
    "File writes are limited to 48,000 bytes each."
)


def stamp():
    return datetime.now(timezone.utc).isoformat()


def write_json(path, value):
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n")
    temp.replace(path)


def version_manifest():
    paths = [ROOT.parent / name for name in ("Dockerfile", "requirements.txt")]
    for directory in ("starter", "prompts", "grading", "fixtures"):
        paths.extend(path for path in (ROOT / directory).rglob("*") if path.is_file()
                     and "__pycache__" not in path.parts and not path.name.startswith("."))
    paths.extend((ROOT.parent / "tests").glob("test_*.py"))
    paths.extend(ROOT / file for file in ("runner.py", "sandbox.py", "providers.py", "provider_worker.py", "fake.py", "config.py", "__main__.py"))
    hashes = {path.relative_to(ROOT.parent).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
              for path in sorted(paths)}
    encoded = json.dumps(hashes, sort_keys=True).encode()
    return {"version": "v1-" + hashlib.sha256(encoded).hexdigest()[:16], "sha256": hashes}


def frozen():
    expected = json.loads((ROOT / "version.json").read_text())
    if expected != version_manifest():
        raise ValueError("Benchmark inputs changed. Review them and run freeze before running candidates.")
    return expected


def redact(value):
    secrets = [value for name, value in os.environ.items() if value and len(value) >= 8 and any(
        marker in name.upper() for marker in ("API_KEY", "TOKEN", "PASSWORD", "SECRET", "CREDENTIAL"))]
    secrets.extend(os.environ[name] for name in SECRET_ENV_NAMES if os.environ.get(name))
    for secret in sorted(set(secrets), key=len, reverse=True):
        value = value.replace(secret, "[REDACTED]")
    return value


def clean(value):
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, list):
        return [clean(item) for item in value]
    if isinstance(value, dict):
        return {k: clean(v) for k, v in value.items() if k.lower() not in
                {"authorization", "api_key", "apikey", "secret", "password", "access_token"}}
    return value


def identity(config):
    fields = ("provider", "model", "base_url", "region", "revision", "size", "quantisation",
              "tools", "parameters", "additional_model_fields", "think", "timeout",
              "retries", "rates", "scenario", "pricing_notes")
    return clean({field: config.get(field) for field in fields})


def remote_call(config, messages, tools, timeout):
    try:
        worker = subprocess.run(
            [sys.executable, "-m", "benchmark.provider_worker"],
            input=json.dumps([config, messages, tools, timeout]), text=True,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=timeout, check=False,
        )
    except subprocess.TimeoutExpired:
        raise ProviderError("timeout", True) from None
    if worker.returncode:
        raise ProviderError("provider_worker_error")
    result = json.loads(worker.stdout)
    if "error" in result:
        raise ProviderError(result["error"], result["retryable"])
    return Reply(**result["reply"])


class Calls:
    def __init__(self, path, config, exercise, role):
        self.path = path
        self.config = config
        self.role = role
        self.logical = 0
        self.attempts = 0
        self.wait = 0.0
        self.delays = 0.0
        self.usage = []
        provider = config["provider"]
        if provider == "fake":
            self.invoke = Fake(ROOT, config, exercise, role == "judge")
        elif provider in CLI_PROVIDERS:
            self.invoke = lambda messages, tools, timeout: cli_chat(config, messages, tools, timeout)
        else:
            self.invoke = lambda messages, tools, timeout: remote_call(config, messages, tools, timeout)

    def event(self, kind, **values):
        with self.path.open("a") as stream:
            stream.write(json.dumps(clean(dict(kind=kind, at=stamp(), role=self.role, **values))) + "\n")

    def call(self, messages, tools=(), deadline=float("inf")):
        self.logical += 1
        self.event("call", turn=self.logical, messages=messages)
        for attempt in range(1, self.config.get("retries", 0) + 2):
            timeout = min(self.config.get("timeout", 60), deadline - monotonic())
            if timeout <= 0:
                raise ProviderError("wall_budget")
            self.attempts += 1
            started = monotonic()
            try:
                reply = self.invoke(messages, tools, timeout)
            except ProviderError as exc:
                error = exc
            except (ValueError, TypeError, KeyError, IndexError, AttributeError, OSError):
                error = ProviderError("invalid_response")
            else:
                seconds = monotonic() - started
                self.wait += seconds
                self.usage.append(reply.usage)
                self.event("response", turn=self.logical, attempt=attempt, seconds=seconds,
                           reply=asdict(reply))
                return reply
            seconds = monotonic() - started
            self.wait += seconds
            self.usage.append({})
            self.event("request_error", turn=self.logical, attempt=attempt, seconds=seconds, error=str(error))
            if not error.retryable or attempt > self.config.get("retries", 0):
                raise error
            delay = min(0.2 * 2 ** (attempt - 1), max(0, deadline - monotonic()))
            self.event("retry_delay", turn=self.logical, attempt=attempt, seconds=delay)
            started = monotonic()
            sleep(delay)
            self.delays += monotonic() - started

    def totals(self):
        rates = self.config.get("rates", {})
        totals = {}
        for key in ("input", "output", "cached", "reasoning"):
            known = [u[key] for u in self.usage if type(u.get(key)) is int and u[key] >= 0]
            totals[key] = dict(reported=sum(known) if known else None, reported_attempts=len(known))
        complete = bool(self.usage) and all(totals[k]["reported_attempts"] == len(self.usage)
                                           for k in ("input", "output"))
        estimate = None
        if complete and {"input", "output"} <= rates.keys():
            prices = []
            for usage in self.usage:
                cached = usage.get("cached")
                if "cached" in rates and (type(cached) is not int or not 0 <= cached <= usage["input"]):
                    break
                cached = cached if "cached" in rates else 0
                prices.append(((usage["input"] - cached) * rates["input"] +
                               cached * rates.get("cached", 0) +
                               usage["output"] * rates["output"]) / 1_000_000)
            if len(prices) == len(self.usage):
                estimate = sum(prices)
        return dict(logical_calls=self.logical, attempts=self.attempts, request_wait_seconds=self.wait,
                    retry_delay_seconds=self.delays, usage=totals, usage_complete=complete,
                    token_cost=dict(estimate=estimate, currency=rates.get("currency"),
                                    basis="per_million_tokens", rates=rates))


def coding_attempt(candidate, workspace, messages, limits, result):
    deadline = monotonic() + limits["wall_seconds"]
    reason = "candidate_call_budget"
    for _ in range(limits["candidate_calls"]):
        if monotonic() >= deadline:
            return "wall_budget"
        reply = candidate.call(messages, TOOLS, deadline)
        result["finish_reason"] = reply.finish
        if reply.finish in TRUNCATED:
            result["truncated"] = True
        if monotonic() >= deadline:
            return "wall_budget"
        if not reply.calls:
            return "truncated" if reply.finish in TRUNCATED else "ended_without_submission"
        messages.append(dict(role="assistant", content=reply.text, calls=reply.calls))
        for call in reply.calls:
            if result["tool_calls"] >= limits["tool_calls"]:
                return "tool_budget"
            remaining = deadline - monotonic()
            if remaining <= 0:
                return "wall_budget"
            result["tool_calls"] += 1
            started = monotonic()
            output = workspace.use(call["name"], call["args"], min(remaining, limits["test_seconds"]))
            seconds = monotonic() - started
            result["tool_seconds"] += seconds
            candidate.event("tool", seconds=seconds, call=call, output=output)
            messages.append(dict(role="tool", id=call["id"], name=call["name"], content=output))
            if workspace.summary is not None:
                return "submitted"
        if result["tool_calls"] >= limits["tool_calls"]:
            return "tool_budget"
    return reason


def parse_judge(text, rubric):
    document = json.loads(text)
    if not isinstance(document, dict) or set(document) != {"criteria"} or not isinstance(document["criteria"], list):
        raise ValueError("invalid_judge_schema")
    seen = set()
    for criterion in document["criteria"]:
        if not isinstance(criterion, dict) or set(criterion) != {"id", "score", "evidence", "rationale"}:
            raise ValueError("invalid_judge_schema")
        key, score = criterion["id"], criterion["score"]
        if (not isinstance(key, str) or key not in rubric or key in seen or
                type(score) is not int or not 0 <= score <= 4 or not all(
                    isinstance(criterion[field], str) and criterion[field].strip()
                    for field in ("evidence", "rationale"))):
            raise ValueError("invalid_judge_schema")
        seen.add(key)
    if seen != set(rubric):
        raise ValueError("invalid_judge_schema")
    document["score_100"] = sum(item["score"] for item in document["criteria"]) * 25 / len(rubric)
    return document


def attempt(directory, exercise, name, cfg, judge_cfg, settings, version, repeat, trusted):
    directory.mkdir()
    started = monotonic()
    limits = LIMITS | settings.get("limits", {})
    result = dict(deployment=name, identity=identity(cfg), judge_identity=identity(judge_cfg),
                  exercise=exercise, repeat=repeat, benchmark_version=version, started_at=stamp(),
                  limits=limits, tool_calls=0, tool_seconds=0.0, test_seconds=0.0, judge_seconds=0.0,
                  candidate_seconds=0.0, truncated=False, status="running", reason=None,
                  tests=None, judge=None, judge_status="not_started", execution="trusted_fixture" if trusted else "docker")
    write_json(directory / "result.json", result)
    events = directory / "events.jsonl"
    candidate = Calls(events, cfg, exercise, "candidate")
    judge = Calls(events, judge_cfg, exercise, "judge")
    prompt = (ROOT / "prompts" / f"{exercise}.md").read_text()
    messages = [dict(role="user", content=prompt)]
    artifact = None
    workspace = None
    if exercise == "coding":
        if not cfg.get("tools", cfg["provider"] == "fake"):
            result.update(status="incompatible", reason="tools_unsupported")
        else:
            image = settings.get("image", "coding-benchmark:1")
            if cfg["provider"] != "fake" and not docker_available(image):
                result.update(status="infrastructure_error", reason="docker_image_unavailable")
            else:
                workspace = CodingWorkspace(ROOT, image, trusted)
            instruction = CODING_INSTRUCTIONS.format(**limits, output=MAX_OUTPUT)
            messages.insert(0, dict(role="system", content=instruction))
    phase = monotonic()
    if result["status"] == "running":
        try:
            if workspace:
                reason = coding_attempt(candidate, workspace, messages, limits, result)
                result.update(status="complete" if reason == "submitted" else "incomplete", reason=reason)
            else:
                reply = candidate.call(messages, deadline=phase + limits["wall_seconds"])
                artifact = reply.text
                result["finish_reason"] = reply.finish
                result["truncated"] = reply.finish in TRUNCATED
                status = "complete"
                reason = "answered"
                if result["truncated"] or not artifact.strip() or reply.calls:
                    status, reason = "incomplete", "truncated" if result["truncated"] else "invalid_answer"
                result.update(status=status, reason=reason)
                (directory / "answer.md").write_text(redact(artifact))
        except ProviderError as exc:
            result.update(status="incomplete" if str(exc) == "wall_budget" else "candidate_error", reason=str(exc))
    result["candidate_seconds"] = monotonic() - phase
    if workspace:
        artifact = workspace.patch()
        (directory / "submission.patch").write_text(redact(artifact))
        if workspace.summary is not None:
            (directory / "submission-summary.txt").write_text(redact(workspace.summary))
        phase = monotonic()
        try:
            result["tests"] = workspace.execute(True, limits["test_seconds"])
        except SandboxError as exc:
            result["tests"] = dict(status="infrastructure_error", reason=str(exc), counts=None, tests=[])
        result["test_seconds"] = monotonic() - phase
        (directory / "pytest.txt").write_text(redact(result["tests"].get("output", result["tests"].get("reason", ""))))
    result["candidate"] = candidate.totals()
    write_json(directory / "result.json", clean(result))
    if artifact is not None:
        phase = monotonic()
        rubric = json.loads((ROOT / "prompts/rubrics.json").read_text())[exercise]
        payload = dict(task=prompt, rubric=rubric, artifact=redact(artifact))
        if workspace:
            payload["tests"] = {key: result["tests"].get(key) for key in ("status", "counts", "tests")}
        try:
            reply = judge.call([
                dict(role="system", content=(ROOT / "prompts/judge.md").read_text()),
                dict(role="user", content=json.dumps(payload)),
            ])
            (directory / "judge-raw.txt").write_text(redact(reply.text))
            if reply.finish in TRUNCATED or reply.calls:
                raise ValueError("invalid_judge_response")
            result["judge"] = parse_judge(reply.text, rubric)
            result["judge_status"] = "scored"
            write_json(directory / "judge.json", clean(result["judge"]))
        except (ValueError, ProviderError) as exc:
            result["judge_status"] = "unavailable"
            result["judge_reason"] = str(exc) if isinstance(exc, ProviderError) else "invalid_judge_response"
        result["judge_seconds"] = monotonic() - phase
    result["judge_metrics"] = judge.totals()
    rates = cfg.get("rates", {})
    if "hourly" in rates:
        result["compute_estimate"] = dict(estimate=rates["hourly"] * result["candidate_seconds"] / 3600,
                                          currency=rates["currency"], basis="candidate_wall_seconds")
    result.update(finished_at=stamp(), elapsed_seconds=monotonic() - started)
    write_json(directory / "result.json", clean(result))
    return result
