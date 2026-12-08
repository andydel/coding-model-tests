"""One remote request in a process the runner can stop at its wall deadline."""

from dataclasses import asdict
import json
import sys

from .providers import ProviderError, bedrock, chat


def main():
    config, messages, tools, timeout = json.load(sys.stdin)
    call = bedrock if config["provider"] == "bedrock" else chat
    try:
        result = {"reply": asdict(call(config, messages, tools, timeout))}
    except ProviderError as exc:
        result = {"error": str(exc), "retryable": exc.retryable}
    except (AttributeError, IndexError, KeyError, TypeError, ValueError, OSError):
        result = {"error": "invalid_response", "retryable": False}
    json.dump(result, sys.stdout)


if __name__ == "__main__":
    main()
