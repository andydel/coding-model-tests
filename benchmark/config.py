import json
import math
import os
import re
import shutil
from urllib.parse import urlsplit

LIMITS = {"candidate_calls": 12, "tool_calls": 30, "wall_seconds": 600, "test_seconds": 45}
CLI_PROVIDERS = {"claude-code": "claude", "codex-cli": "codex"}
PROVIDERS = {"fake", "openai", "ollama", "bedrock", *CLI_PROVIDERS}


def positive(value):
    return type(value) in (int, float) and math.isfinite(value) and value > 0


def require(condition, message):
    if not condition:
        raise ValueError(message)


def deployment(config, name):
    require(isinstance(config, dict), f"{name} must be an object")
    provider = config.get("provider")
    require(provider in PROVIDERS, f"{name} has an invalid provider")
    fields = {"model", "revision", "size", "quantisation", "profile", "region", "key_env", "base_url"}
    for field in fields & config.keys():
        require(isinstance(config[field], str) and bool(config[field].strip()), f"Invalid {name}.{field}")
    for field in ("parameters", "additional_model_fields"):
        require(isinstance(config.get(field, {}), dict), f"Invalid {name}.{field}")
    require(type(config.get("tools", False)) is bool, f"Invalid {name}.tools")
    if provider in CLI_PROVIDERS:
        require(not config.get("key_env") and not config.get("parameters"),
                f"{name} uses local CLI sign-in and default generation settings")
    if provider == "codex-cli":
        require(not config.get("tools"), f"{name} does not support benchmark tools")
    require(positive(config.get("timeout", 60)), f"Invalid {name}.timeout")
    retries = config.get("retries", 0)
    require(type(retries) is int and 0 <= retries <= 5, f"Invalid {name}.retries")
    if provider == "bedrock":
        require("region" in config, f"{name} requires a region")
    if provider != "fake":
        require("model" in config, f"{name} requires a model")
        require(type(config.get("enabled", False)) is bool, f"Invalid {name}.enabled")
    if provider in {"openai", "ollama"}:
        parsed = urlsplit(config.get("base_url", ""))
        require(parsed.scheme in {"http", "https"} and parsed.hostname and not
                any((parsed.username, parsed.password, parsed.query, parsed.fragment)),
                f"Invalid {name}.base_url")
    if "key_env" in config:
        require(re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", config["key_env"]),
                f"Invalid {name}.key_env")
    rates = config.get("rates", {})
    require(isinstance(rates, dict), f"Invalid {name}.rates")
    if rates:
        require(re.fullmatch(r"[A-Z]{3}", rates.get("currency", "")), f"Invalid {name} currency")
        for key in ("input", "output", "cached", "hourly"):
            if key in rates:
                rate = rates[key]
                require(type(rate) in (int, float) and math.isfinite(rate) and rate >= 0,
                        f"Invalid {name} {key} rate")


def load(path):
    config = json.loads(path.read_text())
    deployments = config["deployments"]
    require(isinstance(deployments, dict) and deployments, "Specify at least one deployment")
    for name, entry in deployments.items():
        require(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", name), "Invalid deployment name")
        deployment(entry, name)
    deployment(config["judge"], "judge")
    limits = config.get("limits", {})
    require(isinstance(limits, dict) and limits.keys() <= LIMITS.keys(), "Invalid limits")
    for key, value in limits.items():
        require(type(value) is int and value > 0, f"Invalid limits.{key}")
    image = config.get("image", "coding-benchmark:1")
    require(isinstance(image, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/@-]*", image),
            "Invalid image")
    return config


def usable(config, name):
    if config["provider"] == "fake":
        return
    require(config.get("enabled"), f"{name} must be explicitly enabled in config")
    require(not any("example.invalid" in config.get(key, "") or
                    config.get(key, "").startswith("REPLACE_") for key in ("model", "base_url")),
            f"Replace the deployment placeholders for {name}")
    require(not config.get("key_env") or os.getenv(config["key_env"]),
            f"Set {config.get('key_env')} for {name}")
    executable = CLI_PROVIDERS.get(config["provider"])
    require(not executable or shutil.which(executable), f"Install {executable} for {name}")
