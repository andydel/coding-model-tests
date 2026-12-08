import contextlib
import importlib.util
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from benchmark import providers
from benchmark.__main__ import main
from benchmark.config import load
from benchmark.runner import ROOT
from benchmark.sandbox import CodingWorkspace, test_results as parse_tests
from benchmark.fake import submission

RATES = dict(currency="USD", input=1, cached=0.2, output=3)
CASES = ("working", "broken_join", "broken_tie")
HAVE_TEST_STACK = all(importlib.util.find_spec(name) for name in ("fastapi", "httpx", "pytest"))


class HarnessTest(unittest.TestCase):
    def run_cli(self, directory, overrides=None, selection=()):
        config = {
            "deployments": {
                "timeout": dict(provider="fake", scenario="timeout", retries=1),
                "working": dict(provider="fake", rates=RATES),
                "missing": dict(provider="fake", scenario="missing_usage", rates=RATES),
            },
            "judge": dict(provider="fake"),
        }
        config.update(overrides or {})
        config_file = directory / "config.json"
        config_file.write_text(json.dumps(config))
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            status = main(["run", "--output", str(directory), "--config", str(config_file),
                           "--fake-only", "--trusted-fixtures", *selection])
        self.assertEqual(status, 0)
        return Path(output.getvalue().strip())

    def result(self, run, name, exercise):
        return json.loads((run / f"{name}--{exercise}--001/result.json").read_text())

    def test_two_exercises_and_failure_isolation(self):
        test_run = {
            "status": "complete", "counts": {"passed": 17, "failed": 0, "errors": 0, "skipped": 0},
            "tests": [{"name": "grading.test_orders.test_full_walk", "outcome": "passed"}], "output": "17 passed",
        }
        with tempfile.TemporaryDirectory() as tmp, patch.object(CodingWorkspace, "execute", return_value=test_run):
            run = self.run_cli(Path(tmp))
            result = self.result(run, "working", "coding")
            self.assertEqual(result["reason"], "submitted")
            self.assertEqual(result["candidate"]["logical_calls"], 5)
            self.assertEqual(result["tool_calls"], 5)
            self.assertAlmostEqual(result["candidate"]["token_cost"]["estimate"], 0.000284)
            self.assertEqual(result["judge"]["score_100"], 75)
            self.assertTrue((run / "working--coding--001/submission.patch").read_text())
            self.assertIn("17 passed", (run / "working--coding--001/events.jsonl").read_text())
            self.assertTrue((run / "working--architecture--001/answer.md").is_file())
            failed = self.result(run, "timeout", "architecture")
            self.assertEqual(failed["status"], "candidate_error")
            self.assertEqual(failed["candidate"]["attempts"], 2)
            self.assertEqual(failed["candidate"]["logical_calls"], 1)
            missing = self.result(run, "missing", "architecture")
            self.assertFalse(missing["candidate"]["usage_complete"])
            self.assertIsNone(missing["candidate"]["token_cost"]["estimate"])
            csv = (run / "comparison.csv").read_bytes()
            summary = (run / "summary.md").read_text()
            self.assertIn("## working · coding · Attempt 1", summary)
            self.assertIn("- Wall time ", summary)
            self.assertIn("| Candidate | 5 | 5 |", summary)
            self.assertIn("Deterministic judge response", summary)
            self.assertIn("Unknown (incomplete token usage)", summary)
            with patch.object(providers, "post", side_effect=AssertionError("unexpected network")):
                self.assertEqual(main(["export", str(run)]), 0)
            self.assertEqual(csv, (run / "comparison.csv").read_bytes())
            self.assertEqual(summary, (run / "summary.md").read_text())

    def test_tool_budget_and_invalid_judge(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(CodingWorkspace, "execute", return_value={}):
            run = self.run_cli(Path(tmp), {
                "limits": {"tool_calls": 3},
                "judge": dict(provider="fake", scenario="invalid_judge"),
            }, ("--deployment", "working", "--exercise", "coding"))
            result = self.result(run, "working", "coding")
            self.assertEqual(result["reason"], "tool_budget")
            self.assertEqual(result["status"], "incomplete")
            self.assertEqual(result["judge_status"], "unavailable")
            self.assertTrue((run / "working--coding--001/submission.patch").read_text())

    def test_disabled_capability_and_truncation(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = self.run_cli(Path(tmp), {"deployments": {
                "working": dict(provider="fake", tools=False, scenario="truncated"),
            }})
            self.assertEqual(self.result(run, "working", "coding")["status"], "incompatible")
            self.assertTrue(self.result(run, "working", "architecture")["truncated"])

    def test_protected_paths_and_verified_xml(self):
        workspace = CodingWorkspace(ROOT, "unused")
        self.assertIn("Error", workspace.use("write_file", {"path": "public/test_smoke.py", "content": ""}, 1))
        self.assertIn("Error", workspace.use("write_file", {"path": "app/main.py/extra.py", "content": ""}, 1))
        self.assertIn("Error", workspace.use("read_file", {"path": "grading/seed.sql"}, 1))
        xml = b'<testsuites><testsuite><testcase name="one" classname="test"/><testcase name="two" classname="test"><failure/></testcase></testsuite></testsuites>'
        parsed = parse_tests(1, "test output\n__BENCHMARK_JUNIT__" + xml.hex())
        self.assertEqual(parsed["counts"], dict(passed=1, failed=1, errors=0, skipped=0))

    @unittest.skipUnless(HAVE_TEST_STACK, "Install requirements.txt for real FastAPI/pytest verification")
    def test_frozen_reference_and_mutants(self):
        for scenario in CASES:
            with self.subTest(scenario=scenario):
                workspace = CodingWorkspace(ROOT, "unused", trusted=True)
                workspace.files["app/main.py"] = submission(ROOT, scenario)
                if scenario == "working":
                    self.assertEqual(workspace.execute(False, 30)["counts"]["passed"], 1)
                result = workspace.execute(True, 30)
                self.assertEqual(result["status"], "complete", result["output"])
                if scenario == "working":
                    self.assertEqual(result["counts"], dict(passed=17, failed=0, errors=0, skipped=0), result["output"])
                else:
                    self.assertGreater(result["counts"]["failed"], 0, result["output"])
                    self.assertEqual(result["counts"]["errors"], 0, result["output"])
        with tempfile.TemporaryDirectory() as tmp:
            run = self.run_cli(Path(tmp), {"deployments": {
                name: dict(provider="fake", scenario=name) for name in CASES
            }})
            self.assertEqual(self.result(run, "working", "coding")["tests"]["counts"]["passed"], 17)
            self.assertGreater(self.result(run, "broken_join", "coding")["tests"]["counts"]["failed"], 0)


class AdapterTest(unittest.TestCase):
    def setUp(self):
        self.config = load(Path("benchmark.example.json"))["deployments"]
        self.messages = [
            {"role": "user", "content": "Task"},
            {"role": "assistant", "content": "", "calls": [{"id": "one", "name": "tool", "args": {}}]},
            {"role": "tool", "content": "Result", "id": "one", "name": "tool"},
        ]

    def test_openai_mapping(self):
        fixture = {"choices": [{"finish_reason": "tool_calls", "message": {"tool_calls": [
            {"id": "two", "function": {"name": "tool", "arguments": "{}"}}
        ]}}], "usage": {"prompt_tokens": 20, "completion_tokens": 7,
                        "prompt_tokens_details": {"cached_tokens": 3},
                        "completion_tokens_details": {"reasoning_tokens": 4}}}
        with patch.dict("os.environ", BENCHMARK_API_KEY="fixture-secret"), patch.object(
            providers, "post", return_value=fixture
        ) as post:
            reply = providers.chat(self.config["openai-compatible-example"], self.messages, [], 5)
        url, body, key, timeout = post.call_args.args
        self.assertTrue(url.endswith("/v1/chat/completions"))
        self.assertEqual(body["messages"][-1]["tool_call_id"], "one")
        self.assertEqual(reply.calls[0]["args"], {})
        self.assertEqual(reply.usage["reasoning"], 4)
        self.assertEqual(key, "fixture-secret")

    def test_ollama_mapping(self):
        with patch.dict("os.environ", OLLAMA_PROXY_TOKEN="fixture-secret"), patch.object(
            providers, "post", return_value={"message": {"content": "text"}, "prompt_eval_count": 3,
                                            "eval_count": 4, "done_reason": "stop"}
        ) as post:
            reply = providers.chat(self.config["ollama-example"], self.messages, [], 5)
        url, body, _, _ = post.call_args.args
        self.assertTrue(url.endswith("/api/chat"))
        self.assertEqual(body["messages"][-1]["tool_name"], "tool")
        self.assertEqual(body["options"]["num_predict"], 4096)
        self.assertEqual(reply.usage["output"], 4)

    def test_bedrock_mapping(self):
        body = providers.bedrock_body(self.config["bedrock-example"], self.messages, [])
        self.assertEqual(body["inferenceConfig"]["maxTokens"], 4096)
        self.assertEqual(body["messages"][-1]["content"][0]["toolResult"]["toolUseId"], "one")
        reply = providers.bedrock_reply({
            "output": {"message": {"content": [{"text": "text"}, {"toolUse": {
                "name": "tool", "input": {}, "toolUseId": "id",
            }}]}},
            "stopReason": "tool_use",
            "usage": {"inputTokens": 10, "outputTokens": 5, "cacheReadInputTokens": 2},
        })
        self.assertEqual(reply.calls[0]["id"], "id")
        self.assertEqual(reply.usage["input"], 12)
        self.assertEqual(reply.usage["cached"], 2)
