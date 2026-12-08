"""Translate provider-specific messages and metrics to the runner's contract."""

import json
import os
import subprocess
from tempfile import TemporaryDirectory
from dataclasses import dataclass, field
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener


class ProviderError(Exception):
    def __init__(self, reason, retryable=False):
        super().__init__(reason)
        self.retryable = retryable


@dataclass
class Reply:
    text: str = ""
    calls: list = field(default_factory=list)
    finish: str | None = None
    usage: dict = field(default_factory=dict)


def metrics(raw, input_key, output_key, cached=None, reasoning=None):
    return dict(input=raw.get(input_key), output=raw.get(output_key), cached=cached,
                reasoning=reasoning, cached_is_subset=True, reasoning_is_subset=True, raw=raw)


def cli_chat(config, messages, tools, timeout):
    claude = config["provider"] == "claude-code"
    instruction = "\n\n".join(message["content"] for message in messages if message["role"] == "system")
    conversation = [message for message in messages if message["role"] != "system"]
    prompt = conversation[0]["content"]
    if tools:
        instruction += (
            "\nReturn only JSON of the form {\"calls\":[{\"name\":\"tool_name\",\"args\":{}}]}. "
            "The benchmark executes these calls and returns their results next turn. "
            "Use an empty array if no calls are needed. Available tools:\n" + json.dumps(tools)
        )
        prompt = json.dumps(conversation)
    if claude:
        command = [
            "claude", "--print", "--model", config["model"], "--output-format", "json",
            "--tools", "", "--strict-mcp-config", "--setting-sources", "",
            "--no-session-persistence", "--max-turns", "1", "--system-prompt",
            instruction or "Answer the benchmark task directly.",
        ]
        env = {key: value for key, value in os.environ.items()
               if not key.startswith(("ANTHROPIC_", "CLAUDE_CODE_")) and key != "CLAUDECODE"}
    else:
        command = [
            "codex", "--ask-for-approval", "never", "exec", "--ignore-user-config",
            "--skip-git-repo-check", "--ephemeral", "--sandbox", "read-only",
            "--model", config["model"], "--json",
            "-c", 'forced_login_method="chatgpt"', "-c", 'web_search="disabled"',
            "-c", 'mcp_servers={}', "-c", 'skills.include_instructions=false',
            "--disable", "shell_tool", "--disable", "apps", "--disable", "plugins",
            "--disable", "memories", "--disable", "request_permissions_tool", "-",
        ]
        env = {key: value for key, value in os.environ.items()
               if key not in {"OPENAI_API_KEY", "CODEX_API_KEY", "OPENAI_BASE_URL",
                              "CODEX_CI_ACCESS_TOKEN", "CODEX_ACCESS_TOKEN"}}
        prompt = f"{instruction}\n\nBenchmark input:\n{prompt}"
    try:
        with TemporaryDirectory(prefix="benchmark-cli-") as directory:
            process = subprocess.run(command, input=prompt, text=True, capture_output=True,
                                     cwd=directory, env=env, timeout=timeout, check=False)
    except subprocess.TimeoutExpired:
        raise ProviderError("timeout", True) from None
    except OSError:
        raise ProviderError("cli_unavailable") from None
    if process.returncode:
        raise ProviderError("cli_failed_check_subscription_login")
    try:
        if claude:
            result = json.loads(process.stdout)
            if result.get("is_error") or result.get("subtype") != "success":
                raise ProviderError("claude_code_request_failed")
            answer = result["result"]
            raw = result.get("usage", {})
            usage = metrics(raw, "input_tokens", "output_tokens", raw.get("cache_read_input_tokens"))
            if usage["input"] is not None:
                usage["input"] += raw.get("cache_read_input_tokens", 0) + raw.get("cache_creation_input_tokens", 0)
            finish = result.get("stop_reason")
            calls = []
            if tools and finish != "max_tokens":
                for index, call in enumerate(json.loads(unwrap_json(answer))["calls"]):
                    if not isinstance(call["name"], str) or not isinstance(call["args"], dict):
                        raise ValueError("Invalid tool call")
                    calls.append(dict(id=f"cli-{len(messages)}-{index}", name=call["name"], args=call["args"]))
                answer = ""
            return Reply(answer, calls, finish, usage)
        events = [json.loads(line) for line in process.stdout.splitlines() if line.strip()]
        completed = next(event for event in reversed(events) if event["type"] == "turn.completed")
        answer = next(event["item"]["text"] for event in reversed(events)
                      if event["type"] == "item.completed" and event["item"]["type"] == "agent_message")
        raw = completed.get("usage", {})
        return Reply(unwrap_json(answer), usage=metrics(
            raw, "input_tokens", "output_tokens", raw.get("cached_input_tokens")))
    except (AttributeError, IndexError, KeyError, StopIteration, TypeError, ValueError):
        raise ProviderError("invalid_cli_response") from None


def unwrap_json(text):
    text = text.strip()
    if text.startswith("```json\n") and text.endswith("\n```"):
        return text[8:-4].strip()
    return text


class RefuseRedirects(HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, msg, headers, newurl):
        return None


def post(url, body, key, timeout):
    headers = {"Content-Type": "application/json"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    try:
        request = Request(url, json.dumps(body).encode(), headers)
        with build_opener(RefuseRedirects()).open(request, timeout=timeout) as response:
            return json.load(response)
    except HTTPError as exc:
        raise ProviderError(f"http_{exc.code}", exc.code in {408, 429, 500, 502, 503, 504}) from None
    except TimeoutError:
        raise ProviderError("timeout", True) from None
    except URLError as exc:
        reason = "timeout" if isinstance(exc.reason, TimeoutError) else "transport_error"
        raise ProviderError(reason, True) from None


def chat_messages(messages, ollama):
    result = []
    for msg in messages:
        row = {key: msg[key] for key in ("role", "content")}
        if msg.get("calls"):
            row["tool_calls"] = []
            for item in msg["calls"]:
                args = item["args"]
                function = dict(name=item["name"], arguments=args if ollama else json.dumps(args))
                call = {"function": function}
                if not ollama:
                    call.update(id=item["id"], type="function")
                row["tool_calls"].append(call)
        if msg["role"] == "tool":
            if ollama:
                row["tool_name"] = msg["name"]
            else:
                row["tool_call_id"] = msg["id"]
        result.append(row)
    return result


def decode_args(args):
    if isinstance(args, str):
        try:
            return json.loads(args)
        except ValueError:
            return None
    return args


def chat(config, messages, tools, timeout):
    ollama = config["provider"] == "ollama"
    params = config.get("parameters", {})
    body = {} if ollama else dict(params)
    body.update(model=config["model"], messages=chat_messages(messages, ollama), stream=False)
    if ollama:
        body["options"] = params
        if "think" in config:
            body["think"] = config["think"]
    if tools:
        body["tools"] = [{"type": "function", "function": tool} for tool in tools]
    env = config.get("key_env")
    key = os.getenv(env) if env else None
    if env and not key:
        raise ProviderError("missing_credentials")
    suffix = "/api/chat" if ollama else "/chat/completions"
    result = post(config["base_url"].rstrip("/") + suffix, body, key, timeout)
    choice = result if ollama else result["choices"][0]
    message = choice["message"]
    calls = [
        dict(id=c.get("id", f"call_{i}"), name=c["function"]["name"],
             args=decode_args(c["function"].get("arguments")))
        for i, c in enumerate(message.get("tool_calls") or [])
    ]
    if ollama:
        raw = {k: v for k, v in result.items() if k.endswith(("_count", "_duration"))}
        usage = metrics(raw, "prompt_eval_count", "eval_count")
    else:
        raw = result.get("usage") or {}
        usage = metrics(raw, "prompt_tokens", "completion_tokens",
                        (raw.get("prompt_tokens_details") or {}).get("cached_tokens"),
                        (raw.get("completion_tokens_details") or {}).get("reasoning_tokens"))
    return Reply(message.get("content") or "", calls,
                 choice.get("done_reason" if ollama else "finish_reason"), usage)


def bedrock_body(config, messages, tools):
    body = {"modelId": config["model"], "messages": []}
    for msg in messages:
        role = msg["role"]
        if role == "system":
            body.setdefault("system", []).append({"text": msg["content"]})
            continue
        if role == "tool":
            role = "user"
            blocks = [{"toolResult": dict(toolUseId=msg["id"], content=[{"text": msg["content"]}])}]
        else:
            blocks = [{"text": msg["content"]}] if msg["content"] else []
            blocks.extend({"toolUse": dict(toolUseId=c["id"], name=c["name"], input=c["args"] or {})}
                          for c in msg.get("calls", []))
        if body["messages"] and body["messages"][-1]["role"] == role:
            body["messages"][-1]["content"].extend(blocks)
        else:
            body["messages"].append(dict(role=role, content=blocks))
    if tools:
        body["toolConfig"] = {"tools": [
            {"toolSpec": dict(name=t["name"], description=t["description"],
                              inputSchema={"json": t["parameters"]})} for t in tools
        ]}
    for source, target in (("parameters", "inferenceConfig"),
                           ("additional_model_fields", "additionalModelRequestFields")):
        if config.get(source):
            body[target] = config[source]
    return body


def bedrock_reply(result):
    blocks = result["output"]["message"]["content"]
    calls = [dict(id=t["toolUseId"], name=t["name"], args=t["input"])
             for t in (block["toolUse"] for block in blocks if "toolUse" in block)]
    raw = result.get("usage", {})
    usage = metrics(raw, "inputTokens", "outputTokens", raw.get("cacheReadInputTokens"))
    if usage["input"] is not None:
        usage["input"] += raw.get("cacheReadInputTokens", 0) + raw.get("cacheWriteInputTokens", 0)
    return Reply("".join(block.get("text", "") for block in blocks),
                 calls, result.get("stopReason"), usage)


def bedrock(config, messages, tools, timeout):
    try:
        import boto3
        from botocore.config import Config
        from botocore.exceptions import BotoCoreError, ClientError, ConnectTimeoutError, ReadTimeoutError
    except ImportError:
        raise ProviderError("missing_boto3") from None
    try:
        session = boto3.Session(profile_name=config.get("profile"), region_name=config["region"])
        client = session.client("bedrock-runtime", config=Config(
            connect_timeout=timeout, read_timeout=timeout, retries={"total_max_attempts": 1}))
        return bedrock_reply(client.converse(**bedrock_body(config, messages, tools)))
    except (ConnectTimeoutError, ReadTimeoutError):
        raise ProviderError("timeout", True) from None
    except ClientError as exc:
        code = exc.response["Error"]["Code"]
        retry = code in {"ThrottlingException", "ServiceUnavailableException",
                         "InternalServerException", "ModelNotReadyException"}
        raise ProviderError(code, retry) from None
    except BotoCoreError:
        raise ProviderError("aws_client_error") from None
