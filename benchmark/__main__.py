import argparse
import csv
from html import escape
import json
from pathlib import Path
import sys
import uuid

from .config import load, require, usable
from .runner import EXERCISES, ROOT, SECRET_ENV_NAMES, attempt, frozen, identity, stamp, version_manifest, write_json


def comparison(result):
    tests = result.get("tests") or {}
    counts = tests.get("counts") or {}
    candidate = result.get("candidate") or {}
    judge = result.get("judge_metrics") or {}
    row = {key: result.get(key) for key in (
        "benchmark_version", "deployment", "exercise", "repeat", "status", "reason", "truncated",
        "tool_calls", "candidate_seconds", "tool_seconds", "test_seconds", "judge_seconds", "elapsed_seconds",
        "judge_status",
    )}
    row["test_status"] = tests.get("status")
    row.update({f"tests_{key}": counts.get(key) for key in ("passed", "failed", "errors", "skipped")})
    row["judge_score"] = (result.get("judge") or {}).get("score_100")
    for role, values in (("candidate", candidate), ("judge", judge)):
        for key in ("logical_calls", "attempts", "usage_complete", "request_wait_seconds", "retry_delay_seconds"):
            row[f"{role}_{key}"] = values.get(key)
        for key in ("input", "output", "cached", "reasoning"):
            row[f"{role}_{key}_tokens"] = values.get("usage", {}).get(key, {}).get("reported")
        for key in ("estimate", "currency"):
            row[f"{role}_token_cost_{key}"] = values.get("token_cost", {}).get(key)
    row["compute_estimate"] = result.get("compute_estimate", {}).get("estimate")
    row["compute_currency"] = result.get("compute_estimate", {}).get("currency")
    return row


def cost_label(metrics, identity):
    cost = metrics.get("token_cost") or {}
    estimate = cost.get("estimate")
    if estimate is not None:
        return f"{estimate:.6g} {cost['currency']}"
    if not metrics.get("attempts"):
        return "—"
    if not metrics.get("usage_complete"):
        return "Unknown (incomplete token usage)"
    if not {"input", "output"} <= (cost.get("rates") or {}).keys():
        if identity.get("provider") in {"claude-code", "codex-cli"}:
            return "Unknown (subscription, no per-token rates configured)"
        return "Unknown (no per-token rates configured)"
    return "Unknown (cached-token usage unavailable or invalid)"


def report_number(value, spec=","):
    return "—" if value is None else format(value, spec)


def judge_text(value):
    return escape(" ".join(value.splitlines()), quote=False).replace("[", r"\[")


def attempt_details(result, row):
    lines = [
        "",
        f"## {row['deployment']} · {row['exercise']} · Attempt {row['repeat']}",
        "",
        f"- Wall time {report_number(row['elapsed_seconds'], '.2f')} s",
        f"- Candidate {report_number(row['candidate_seconds'], '.2f')} s, including "
        f"{report_number(row['tool_calls'])} tool calls ({report_number(row['tool_seconds'], '.2f')} s)",
        f"- Verification {report_number(row['test_seconds'], '.2f')} s · "
        f"Judging {report_number(row['judge_seconds'], '.2f')} s",
        "",
        "| Role | Turns / calls | Request attempts | Input tokens | Output tokens | Total tokens | Cached input |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for role in ("candidate", "judge"):
        input_tokens = row[f"{role}_input_tokens"]
        output_tokens = row[f"{role}_output_tokens"]
        complete = row[f"{role}_usage_complete"]
        total = input_tokens + output_tokens if complete and None not in (input_tokens, output_tokens) else None
        partial = " (partial)" if not complete and any(
            row[f"{role}_{key}_tokens"] is not None for key in ("input", "output", "cached")) else ""
        lines.append(
            f"| {role.title()}{partial} | {report_number(row[f'{role}_logical_calls'])} "
            f"| {report_number(row[f'{role}_attempts'])} | {report_number(input_tokens)} "
            f"| {report_number(output_tokens)} | {report_number(total)} "
            f"| {report_number(row[f'{role}_cached_tokens'])} |"
        )
    lines.extend(["", "### Judge feedback", ""])
    judgment = result.get("judge") or {}
    if judgment.get("criteria"):
        for item in judgment["criteria"]:
            label = judge_text(item["id"].replace("_", " ").capitalize())
            lines.append(f"- **{label} ({item['score']}/4)** — {judge_text(item['rationale'])} "
                         f"*Evidence:* {judge_text(item['evidence'])}")
    else:
        reason = result.get("judge_reason") or row["judge_status"] or "no saved judgment"
        lines.append(f"No judgment available ({judge_text(reason.replace('_', ' '))}).")
    return lines


def export(directory):
    paths = sorted(directory.glob("*/result.json"))
    require(paths, "No saved attempt results found")
    results = [json.loads(path.read_text()) for path in paths]
    rows = [comparison(result) for result in results]
    with (directory / "comparison.csv").open("w", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    lines = [
        "# Benchmark summary", "",
        "| Deployment | Exercise | Repeat | Outcome | Tests pass/fail/error/skip | Judge / 100 | Candidate cost | Judge cost |",
        "| --- | --- | ---: | --- | --- | ---: | ---: | ---: |",
    ]
    for result, row in zip(results, rows):
        tests = "/".join(str(row[f"tests_{key}"]) for key in ("passed", "failed", "errors", "skipped"))
        if row["tests_passed"] is None:
            tests = row["test_status"] or "—"
        outcome = row["status"]
        if row["reason"]:
            outcome += f" ({row['reason']})"
        candidate_cost = cost_label(result.get("candidate") or {}, result.get("identity") or {})
        judge_cost = cost_label(result.get("judge_metrics") or {}, result.get("judge_identity") or {})
        if row["truncated"] and row["reason"] != "truncated":
            outcome += " [truncated response]"
        score = report_number(row["judge_score"], ".1f")
        lines.append(f"| {row['deployment']} | {row['exercise']} | {row['repeat']} | {outcome} | "
                     f"{tests} | {score} | {candidate_cost} | {judge_cost} |")
    lines.extend(["", "Cached tokens are included in input. Request attempts include retries."])
    for result, row in zip(results, rows):
        lines.extend(attempt_details(result, row))
    (directory / "summary.md").write_text("\n".join(lines) + "\n")


def run(args, config):
    deployments = config["deployments"]
    selected = args.deployment or [
        name for name, entry in deployments.items()
        if entry["provider"] == "fake" or (args.live and entry.get("enabled"))
    ]
    require(selected and len(set(selected)) == len(selected), "Select distinct deployments")
    require(all(name in deployments for name in selected), "Unknown deployment")
    exercises = args.exercise or EXERCISES
    require(len(set(exercises)) == len(exercises), "Select distinct exercises")
    require(args.repeat > 0, "Repeat must be positive")
    judge = config["judge"]
    SECRET_ENV_NAMES.update(entry["key_env"] for entry in [judge, *deployments.values()] if entry.get("key_env"))
    remote = [name for name in selected if deployments[name]["provider"] != "fake"]
    if judge["provider"] != "fake":
        remote.append("judge")
    require(not remote or args.live, "Remote calls require --live")
    require(not args.trusted_fixtures or not remote, "--trusted-fixtures requires fake candidates and judge")
    version = frozen()
    label = "-".join(selected)[:100].rstrip("-_")
    directory = args.output / f"run-{label}-{uuid.uuid4().hex[:12]}"
    directory.mkdir(parents=True)
    manifest = dict(benchmark=version, started_at=stamp(), deployments=selected,
                    exercises=exercises, repetitions=args.repeat,
                    deployment_config={name: identity(deployments[name]) for name in selected},
                    judge=identity(judge), mode="live" if remote else "fake",
                    trusted_fixtures=args.trusted_fixtures, image=config.get("image", "coding-benchmark:1"))
    write_json(directory / "manifest.json", manifest)
    for name in selected:
        for exercise in exercises:
            for index in range(1, args.repeat + 1):
                job = directory / f"{name}--{exercise}--{index:03}"
                cfg = deployments[name]
                try:
                    usable(cfg, name)
                    usable(judge, "judge")
                except ValueError as exc:
                    job.mkdir()
                    write_json(job / "result.json", dict(
                        benchmark_version=version["version"], deployment=name, exercise=exercise,
                        repeat=index, status="configuration_error", reason=str(exc)))
                else:
                    attempt(job, exercise, name, cfg, judge, config, version["version"],
                            index, args.trusted_fixtures)
                export(directory)
    write_json(directory / "manifest.json", dict(manifest, finished_at=stamp()))
    print(directory)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python -m benchmark")
    commands = parser.add_subparsers(dest="command", required=True)
    execute = commands.add_parser("run")
    validate = commands.add_parser("validate")
    commands.add_parser("freeze")
    exporter = commands.add_parser("export")
    exporter.add_argument("directory", type=Path)
    for command in (execute, validate):
        command.add_argument("--config", type=Path, default=Path("benchmark.example.json"))
    execute.add_argument("--deployment", action="append")
    execute.add_argument("--exercise", action="append", choices=EXERCISES)
    execute.add_argument("--repeat", type=int, default=1)
    mode = execute.add_mutually_exclusive_group()
    mode.add_argument("--live", action="store_true")
    mode.add_argument("--fake-only", action="store_true")
    execute.add_argument("--trusted-fixtures", action="store_true")
    execute.add_argument("--output", type=Path, default=Path("runs"))
    args = parser.parse_args(argv)
    try:
        if args.command == "freeze":
            manifest = version_manifest()
            write_json(ROOT / "version.json", manifest)
            print(manifest["version"])
        elif args.command == "export":
            export(args.directory)
        elif args.command == "validate":
            load(args.config)
            print(f"Configuration valid. Frozen benchmark {frozen()['version']}.")
        else:
            run(args, load(args.config))
    except (KeyError, ValueError, TypeError, OSError) as exc:
        from .runner import redact

        print(f"benchmark: {redact(str(exc))}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
