# AutoResearch SDK

[![PyPI version](https://img.shields.io/pypi/v/alfred-autoresearch.svg)](https://pypi.org/project/alfred-autoresearch/)
[![Python](https://img.shields.io/pypi/pyversions/alfred-autoresearch.svg)](https://pypi.org/project/alfred-autoresearch/)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](https://opensource.org/licenses/MIT)

**Standalone Python SDK for autonomous experiment loops.**

Try ideas, keep what works, discard what doesn't, never stop.

Inspired by [karpathy/autoresearch](https://github.com/karpathy/autoresearch) and the OpenClaw AutoResearch plugin.

## Features

- 🔄 **Experiment Loop Engine** — init → run → log → improve → repeat (a PDCA loop: plan/description, do/run, check/confidence, act/keep-discard)
- 📊 **Statistical Confidence** — MAD-based noise floor to distinguish real improvements from noise
- 💰 **Budget Guard** — per-experiment caps on wall-clock time, iterations and API calls, with an explicit `budget_exhausted` circuit breaker (never a raw crash)
- 🔁 **Explicit PDCA Cycles** — `autoresearch cycle` groups runs into Plan/Do/Check/Act; kaizen scorecard in `status --json`
- 📝 **Ideas Backlog + Learnings Log** — failed experiments generate ideas (deduplicated); lessons learned live in a separate log (`log --learning`)
- 📈 **State Persistence** — JSONL results log, survives restarts
- 📄 **Session Reports** — `autoresearch report` regenerates a Markdown summary of everything tried
- 🤖 **Agent-friendly** — `--json` on every command with documented exit codes (0 ok / 1 no state / 2 usage)
- 👥 **Multi-agent** — `--agent <id>` isolates pending state per agent; fcntl locking keeps concurrent appends safe
- 🔌 **Pluggable runners** — subprocess (default), in-process Python callables, or fixed commands with enriched env/timeout
- 🛡️ **Hardened wrapper template** — `templates/autoresearch.sh` validates lock, timeout, budget and METRIC output on every benchmark invocation
- 🛠️ **CLI** — Full command-line interface with rich output
- 🐍 **Pure Python** — Zero external dependencies required (only `rich` + `click`)
- 📦 **OpenClaw Compatible** — Same JSONL format as the OpenClaw AutoResearch plugin

## Installation

```bash
pip install autoresearch
```

## Quick Start

### CLI

```bash
# Initialize experiment (budget caps are optional but recommended)
autoresearch init --name "optimize-latency" --metric latency_ms --direction lower --unit ms \
  --max-iterations 12 --budget-wall-clock 300 --budget-api-calls 40

# Run baseline
autoresearch run -c "./benchmark.sh"

# Log result
autoresearch log -d "Baseline measurement"

# Make changes, run again
autoresearch run -c "./benchmark.sh"
autoresearch log -d "Added caching layer"

# Discard bad idea
autoresearch run -c "./benchmark.sh"
autoresearch log -s discard -d "Thread pool didn't help" -i "Try async I/O instead"

# Check status (human or machine-readable)
autoresearch status
autoresearch status --json

# Review the ideas backlog (deduplicated)
autoresearch ideas

# Pop the oldest idea as the hypothesis for the next run
autoresearch ideas --next

# Record a lesson learned (separate from the ideas backlog)
autoresearch log -d "Added caching layer" --learning "caching cut p95 in half"
autoresearch learnings

# Explicit PDCA cycles + kaizen scorecard
autoresearch cycle
autoresearch status --json   # exposes "budget" and "kaizen" blocks

# Regenerate the session report (autoresearch.md)
autoresearch report

# Multi-agent: isolated pending per agent
autoresearch run -c "./benchmark.sh" --agent coder
autoresearch log -d "Added caching" --agent coder

# Machine-readable JSON on any command
autoresearch run -c "./benchmark.sh" --json
autoresearch ideas --json

# List known experiments (optional registry, $AUTORESEARCH_HOME)
autoresearch experiments
```

### Python API (pluggable runner, in-process benchmark)

```python
from autoresearch import AutoResearch
from autoresearch.runners import CallableRunner

ar = AutoResearch(name="x", metric="score", cwd=".",
                  runner=CallableRunner(lambda: "METRIC score=42"))
ar.init()
ar.run("n/a")
ar.log("callable benchmark")
```

### Python API

```python
from autoresearch import AutoResearch

# Initialize
ar = AutoResearch(
    name="optimize-latency",
    metric="latency_ms",
    direction="lower",  # lower is better
    unit="ms",
)

ar.init()

# Run baseline
result = ar.run("./benchmark.sh")
print(f"Passed: {result.passed}, Duration: {result.duration_seconds:.1f}s")
ar.log("Baseline measurement")

# Run experiment
result = ar.run("./benchmark.sh")
if result.passed:
    ar.log("Added Redis caching")
else:
    ar.log("Crashed", status="crash")

# Discard with idea
result = ar.run("./benchmark.sh")
ar.discard_with_idea("Thread pool overhead", "Try event loop instead")

# Check confidence
print(f"Confidence: {ar.confidence}")
print(f"Best: {ar.best_metric} vs Baseline: {ar.baseline_metric}")

# Export results
import json
print(json.dumps(ar.get_status(), indent=2))
```

## How It Works

### The Loop

```
SCAN → HYPOTHESIS → EXPERIMENT → MEASURE → INTEGRATE → repeat
```

1. **SCAN** — Identify optimization opportunities
2. **HYPOTHESIS** — Form a testable hypothesis
3. **EXPERIMENT** — Make the change and run the benchmark
4. **MEASURE** — Parse metrics, compare to baseline
5. **INTEGRATE** — Keep if better, discard if worse, log idea for future

### Confidence Scoring

AutoResearch uses **Median Absolute Deviation (MAD)** as the noise floor:

| Confidence | Meaning |
|-----------|---------|
| ≥ 2.0x | Improvement is likely real ✅ |
| 1.0-2.0x | Above noise but marginal ⚠️ |
| < 1.0x | Within noise, re-run to confirm ❓ |

This prevents false positives from natural variance.

### Output Format

Your benchmark script should output `METRIC name=value` lines:

```bash
#!/bin/bash
set -euo pipefail

# Run your benchmark
result=$(./my_benchmark)

# Output metrics
echo "METRIC latency_ms=$result"
echo "METRIC throughput_qps=$(echo '10000 / ' $result | bc)"
```

### Persistence

All results are stored in `autoresearch.results.jsonl`:

```jsonl
{"type": "config", "name": "optimize-latency", "metricName": "latency_ms", "metricUnit": "ms", "bestDirection": "lower"}
{"run": 1, "commit": "abc1234", "metric": 142.5, "metrics": {"latency_ms": 142.5}, "status": "keep", "baseline": true, "description": "Baseline", "timestamp": 1713888000, "segment": 0, "confidence": null}
```

### Ideas Backlog

Discarded experiments append to `autoresearch.ideas.md`:

```markdown
- Try async I/O instead of thread pool
- Consider connection pooling for database
- Pre-compute lookup table for hot path
```

## Benchmark Wrapper (templates/autoresearch.sh)

A hardened, versioned wrapper template that eliminates the *"INFRA declares a
script that does not exist"* failure class: every benchmark invocation is
validated before its result is trusted.

```bash
# Single measurement (default): validate + run once
bash templates/autoresearch.sh -- ./benchmark.sh

# Budgeted loop: 12 iterations, 60s per run, 10 minutes total
bash templates/autoresearch.sh --timeout 60 --max-iterations 12 --wall-clock 600 -- ./benchmark.sh

# Machine-readable summary line appended to stdout
bash templates/autoresearch.sh --json -- ./benchmark.sh
```

What it validates:

| Check | Behavior |
|-------|----------|
| Strict mode | `set -euo pipefail` — no silent partial failures |
| Lock | exclusive `flock` (`.autoresearch-wrapper.lock`); a second wrapper fails fast, never queues |
| METRIC output | fails loudly when the command emits no `METRIC name=value` lines (missing script, plumbing-only runs) |
| Timeout | per-iteration `timeout(1)`; exit code 124 on kill |
| Budget | `--max-iterations` + `--wall-clock` cap; a budget stop after ≥1 iteration exits 0 with `status=budget_exhausted` |

Exit codes: `0` ok (including planned budget stop) · `1` validation failure
(lock held, no METRIC lines, empty budget) · `2` usage error · `124` timeout.

Copy the template into your project and adapt the benchmark command — the
checks travel with it.

## Architecture

```
autoresearch/
├── src/autoresearch/
│   ├── __init__.py        # Public API
│   ├── budget.py          # Per-experiment budget guard (QW3)
│   ├── core/
│   │   ├── engine.py      # Experiment loop engine
│   │   ├── confidence.py  # Statistical confidence (MAD)
│   │   └── metrics.py     # METRIC name=value parser
│   ├── cli.py             # Rich CLI interface
│   ├── utils/
│   └── metrics/
├── templates/
│   └── autoresearch.sh    # Hardened benchmark wrapper (E1)
├── tests/
│   ├── test_autoresearch.py  # Engine, confidence, metrics, ideas, report
│   ├── test_budget.py        # Budget guard
│   ├── test_cycle.py         # PDCA cycles, kaizen scorecard, learnings
│   ├── test_wrapper_script.py# Wrapper template (real bash execution)
│   └── test_cli.py           # CLI end-to-end
├── docs/
│   ├── arquitectura.md    # Architecture review + ADRs (Spanish)
│   ├── roadmap.md         # Prioritized roadmap: multi-agent / CLI / PDCA-Kaizen
│   └── manual_usuario.md  # User guide (Spanish)
├── CHANGELOG.md
├── pyproject.toml
└── README.md
```

See `docs/arquitectura.md` for the full architecture review and `docs/roadmap.md`
for the prioritized improvement proposal (multi-agent generalization, reusable
CLI, integrated PDCA/Kaizen cycles).

## Comparison with OpenClaw AutoResearch Plugin

**Decision (E4, deepresearch 2026-12-08):** the SDK is the recommended
operative loop for the fleet — registry (`AUTORESEARCH_HOME`), inter-process
locking, per-agent pending, explicit `no-metric` handling, budget guards and
PDCA/kaizen tooling live here first. The OpenClaw plugin stays disabled by
default and is only useful for conversational invocation of the four tools;
it has no budget guards, no dedup and its own (duplicated) state home.

| Feature | OpenClaw Plugin | Python SDK |
|---------|----------------|------------|
| Experiment loop | ✅ (via tools) | ✅ (API + CLI) |
| Confidence scoring | ✅ (MAD) | ✅ (MAD, same algorithm) |
| Ideas backlog | ✅ | ✅ (+ dedup, `--next` pop) |
| Learnings log | ❌ (mixed with ideas) | ✅ (separate log) |
| Budget guard (time/iterations/API calls) | ❌ | ✅ (circuit breaker) |
| Hardened benchmark wrapper | ❌ | ✅ (templates/autoresearch.sh) |
| PDCA cycles + kaizen scorecard | ❌ | ✅ |
| State persistence | ✅ (JSONL) | ✅ (JSONL, compatible) |
| Git integration | ✅ (auto checkout) | ⚠️ (commit tracking only) |
| Session management | ✅ (OpenClaw sessions) | ❌ (standalone) |
| Rich output | ✅ | ✅ (click + rich) |
| OpenClaw required | ✅ | ❌ |
| Python importable | ❌ | ✅ |

## License

MIT — Use it however you want.

## Author

Jose Manuel Sabarís García ([@llllJokerllll](https://github.com/llllJokerllll))

## Acknowledgments

- [karpathy/autoresearch](https://github.com/karpathy/autoresearch) — Original concept
- [OpenClaw AutoResearch Plugin](https://github.com/openclaw/openclaw) — Confidence algorithm and JSONL format
