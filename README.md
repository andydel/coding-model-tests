# Coding model benchmark

Compare deployments on a tool-assisted FastAPI/SQLite task and a single-call
storage architecture task. The runner uses Python 3.11 or newer. Python 3.12
matches the container and is the recommended version for the pinned test stack.

## Offline run

Start Docker and build the test image once from the project directory. The build
fetches the Python base image and pinned test dependencies. Runs using the
prepared image require no network access, credentials, model weights or tokens.

```sh
docker build -t coding-benchmark:1 .
python3 -m benchmark validate
python3 -m benchmark run --fake-only
```

The last command runs both exercises serially and prints the run directory.
For a Docker-free check using only the checked-in scripted submissions, install
the test stack and opt into trusted fixture execution.

```sh
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python -m benchmark run --fake-only --trusted-fixtures
python -m unittest discover -s tests -v
```

The public and hidden test phases get separate clean containers and databases.
Containers use no network or host mounts, run the test code without root, and
have limits for CPU, memory, processes, temporary storage and output. Only
Python files under `app/` can be edited with the model's tools. The public
smoke test uses `app.main:app` and injects a database via `BENCHMARK_DB`. The
hidden verifier starts from the starter and overlays only the submitted
application files. Judge requests contain the task, rubric and artifact, plus
the trusted test IDs and outcomes for coding.

## Live configuration

Copy `benchmark.example.json`, replace the placeholders, and enable the chosen
deployment. Set `tools` only after confirming that deployment supports the
adapter's tool calling format. Otherwise coding is recorded as incompatible
and architecture can still run.

| Adapter | Required setup |
| --- | --- |
| Bedrock | Install `boto3`. If you sign in with `aws login`, install `boto3` and `botocore[crt]` in the benchmark's Python environment. Set the region and model or inference-profile ID. The adapter uses the AWS credential chain with an optional `profile`, and sends `parameters` and `additional_model_fields` to Converse. |
| Remote Ollama | Set the server or authenticated proxy base URL and exact model tag. `parameters` maps to Ollama options, with optional `think` and bearer auth from `key_env`. |
| OpenAI compatible | Set the API base URL including any `/v1` prefix, model ID, chat generation parameters and API key environment variable. |
| Claude Code | Install `claude` and sign in with `claude auth login --claudeai`. Coding turns request benchmark tool calls as JSON. Claude Code's own tools are disabled. |
| Codex CLI | Install `codex` and sign in with ChatGPT using `codex login`. The adapter supports text responses for judging and architecture. |

The initial subscription run uses Claude Opus 5.5 and GPT-6.2 Sol as judge.
The coding exercise requires the Docker image built in the offline setup.

```sh
python3 -m benchmark validate --config benchmark.claudopus55.json
python3 -m benchmark run --config benchmark.claudopus55.json --live
```

Add `--exercise architecture` to run without Docker. Both CLIs use their
local sign-ins. Usage is subject to each subscription plan's limits.

Record the model revision, size and quantisation where confirmed. For a live
judge, replace the fake `judge` object with an enabled deployment entry using a
pinned model ID or revision and deterministic settings where supported. A fake
judge emits scripted scores and is intended for workflow checks.

```sh
python3 -m benchmark validate --config benchmark.local.json
python3 -m benchmark run --config benchmark.local.json --live \
  --deployment openai-compatible-example --repeat 3
```

Repeat `--deployment` or `--exercise` to select several. Remote endpoints
require `--live` even when configured. The verifier image is needed for coding.
Set `timeout` per request and `retries` for transient request errors. Each
default coding attempt gets 12 candidate calls, 30 tool calls and 600 seconds.
Limits and provider generation options are recorded alongside results.

For each deployment and judge, set `rates.currency` and `rates.input` and
`rates.output` per million tokens. Set `rates.cached` for cached input when
the adapter exposes it. Missing rates or billable usage leave estimates
unknown. Bedrock cache-write tokens are included in input usage and priced at
the configured standard input rate, so deployments with cache-write premiums
need that difference accounted for outside the estimate. Use `pricing_notes`
to record the rate source or billing differences. An optional candidate hourly
rate gives a separate compute estimate based on candidate wall time.

## Read or rebuild reports

Each run contains a versioned manifest, comparison CSV, Markdown summary,
and per-attempt JSON, event stream and artifacts. New run directories include
the selected deployment names and a unique suffix, such as
`runs/run-claudopus55-0123456789ab`. The Markdown summary shows per-exercise
elapsed time, candidate turns, judge calls, token usage and rubric feedback.
Read pytest correctness
counts independently from judged design scores. A submitted patch can still
fail tests, and verifier infrastructure errors make correctness unavailable.
The architecture answer is retained even when the provider reports
truncation. The summary explains unavailable cost estimates, which appear
as empty values in CSV. Subscription sign-in reports usage without per-token
billing rates, so the subscription config leaves those rates unset.
Candidate turns, tool calls, request attempts and
judge calls are distinct. Model-specific token breakdowns retain their raw
provider fields in the event log. The timing columns can overlap with the
reported phase wall times and should be read individually.

```sh
python3 -m benchmark export runs/run-REPLACE_WITH_ID
```

Export reads saved results only. Test failures and candidate errors are stored
as benchmark outcomes. Check the report to determine which attempts completed.

## Version benchmark changes

Review changes to prompts, fixtures, starter, rubrics, tests or runner, run
the harness tests, then run `python3 -m benchmark freeze`. Keep the resulting
`benchmark/version.json` with the benchmark. Runs check the manifest before
calling providers. Use a separate version for changed backend guarantees,
and compare results only when exercise versions and effective settings match.
