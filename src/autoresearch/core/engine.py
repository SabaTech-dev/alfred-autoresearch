"""Core experiment engine — the heart of AutoResearch."""

from __future__ import annotations

import fcntl
import json
import subprocess
import time
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

if TYPE_CHECKING:
    from autoresearch.runners import Runner

from autoresearch.budget import Budget, BudgetExhaustedError
from autoresearch.core.confidence import compute_confidence, describe_confidence
from autoresearch.core.metrics import parse_metric_lines


class RunStatus(str, Enum):
    KEEP = "keep"
    DISCARD = "discard"
    CRASH = "crash"
    PENDING = "pending"
    NO_METRIC = "no-metric"


class Direction(str, Enum):
    LOWER = "lower"
    HIGHER = "higher"


@dataclass(frozen=True)
class SecondaryMetricDef:
    name: str
    unit: str


@dataclass
class Run:
    """A single experiment run."""

    run: int
    commit: str
    metric: float
    metrics: dict[str, float]
    status: RunStatus
    baseline: bool
    description: str
    timestamp: float
    segment: int
    confidence: float | None
    agent: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "run": self.run,
            "commit": self.commit,
            "metric": self.metric,
            "metrics": self.metrics,
            "status": self.status.value,
            "baseline": self.baseline,
            "description": self.description,
            "timestamp": self.timestamp,
            "segment": self.segment,
            "confidence": self.confidence,
            "agent": self.agent,
        }


@dataclass
class ExperimentConfig:
    """Experiment configuration."""

    name: str | None = None
    metric_name: str = "metric"
    metric_unit: str = ""
    best_direction: Direction = Direction.LOWER
    secondary_metrics: list[SecondaryMetricDef] = field(default_factory=list)
    files_in_scope: list[str] = field(default_factory=list)
    off_limits: list[str] = field(default_factory=list)
    constraints: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "type": "config",
            "name": self.name,
            "metricName": self.metric_name,
            "metricUnit": self.metric_unit,
            "bestDirection": self.best_direction.value,
        }


@dataclass
class ExecutionResult:
    """Result of running a command."""

    command: str
    exit_code: int | None
    duration_seconds: float
    passed: bool
    crashed: bool
    timed_out: bool
    stdout: str
    stderr: str

    @property
    def combined_output(self) -> str:
        parts = [self.stdout, self.stderr]
        return "\n".join(p for p in parts if p.strip())

    def tail_output(self, lines: int = 80) -> str:
        """Return the last ``lines`` lines of combined output."""
        combined = self.combined_output
        if not combined:
            return ""
        return "\n".join(combined.split("\n")[-lines:])


class AutoResearch:
    """
    Autonomous experiment loop engine.

    Usage:
        ar = AutoResearch(name="optimize-latency", metric="latency_ms", direction="lower")
        ar.init()
        ar.run("./benchmark.sh")  # Baseline
        ar.log("Baseline measurement")
        # ... make changes ...
        ar.run("./benchmark.sh")
        ar.log("After caching optimization")
    """

    DEFAULT_TIMEOUT = 600  # seconds
    RESULTS_LOG = "autoresearch.results.jsonl"
    IDEAS_FILE = "autoresearch.ideas.md"
    LEARNINGS_FILE = "autoresearch.learnings.md"
    SESSION_DOC = "autoresearch.md"
    CHECKPOINT_FILE = "autoresearch.checkpoint.json"
    LOCK_FILE = ".autoresearch.lock"

    def __init__(
        self,
        name: str = "",
        metric: str = "metric",
        direction: Literal["lower", "higher"] = "lower",
        unit: str = "",
        cwd: str | Path | None = None,
        timeout: int = DEFAULT_TIMEOUT,
        agent: str | None = None,
        runner: Runner | None = None,
        secondary_metrics: list[SecondaryMetricDef] | None = None,
        files_in_scope: list[str] | None = None,
        off_limits: list[str] | None = None,
        constraints: list[str] | None = None,
        budget: Budget | None = None,
        api_calls_used: Callable[[], int] | None = None,
    ):
        self._cwd = Path(cwd) if cwd else Path.cwd()
        self._config = ExperimentConfig(
            name=name or None,
            metric_name=metric,
            metric_unit=unit,
            best_direction=Direction(direction),
            secondary_metrics=secondary_metrics or [],
            files_in_scope=files_in_scope or [],
            off_limits=off_limits or [],
            constraints=constraints or [],
        )
        self._timeout = timeout
        self._agent = agent
        self._budget = budget
        self._api_calls_used = api_calls_used
        self._started_at: float | None = None
        from autoresearch.runners import SubprocessRunner

        self._runner: Runner = runner if runner is not None else SubprocessRunner()
        self._runs: list[Run] = []
        self._pending: Run | None = None
        self._current_segment = 0
        self._current_run_index = 0
        self._total_runs = 0
        self._baseline_metric: float | None = None
        self._best_metric: float | None = None
        self._confidence: float | None = None
        self._initialized = False
        self._ideas_popped = 0

        # Load existing state if any
        self._load_state()

        # A budget applied directly to a resumed experiment starts its wall
        # clock now unless persisted state already carried one.
        if self._budget is not None and self._started_at is None:
            self._started_at = time.time()

    # --- Properties ---

    @property
    def cwd(self) -> Path:
        return self._cwd

    @property
    def config(self) -> ExperimentConfig:
        return self._config

    @property
    def runs(self) -> list[Run]:
        return list(self._runs)

    @property
    def last_run(self) -> Run | None:
        return self._runs[-1] if self._runs else None

    @property
    def baseline_metric(self) -> float | None:
        return self._baseline_metric

    @property
    def best_metric(self) -> float | None:
        return self._best_metric

    @property
    def confidence(self) -> float | None:
        return self._confidence

    @property
    def total_runs(self) -> int:
        return self._total_runs

    @property
    def current_segment(self) -> int:
        return self._current_segment

    @property
    def is_initialized(self) -> bool:
        return self._initialized

    @property
    def has_pending(self) -> bool:
        return self._pending is not None

    @property
    def budget(self) -> Budget | None:
        return self._budget

    def budget_status(self) -> dict[str, Any]:
        """Snapshot of the budget guard state for status/CLI consumption."""
        budget = self._budget
        configured = budget is not None
        elapsed: float | None = None
        if configured and self._started_at is not None:
            elapsed = time.time() - self._started_at
        exhausted = False
        exhausted_reason: str | None = None
        if configured:
            try:
                self._check_budget()
            except BudgetExhaustedError as e:
                exhausted = True
                exhausted_reason = e.reason
        api_used = (
            self._api_calls_used()
            if self._api_calls_used
            else self._current_run_index + (1 if self._pending else 0)
        )
        return {
            "configured": configured,
            "max_iterations": budget.max_iterations if budget else None,
            "max_wall_clock_seconds": budget.max_wall_clock_seconds if budget else None,
            "max_api_calls": budget.max_api_calls if budget else None,
            "iterations_used": self._current_run_index,
            "wall_clock_elapsed_seconds": elapsed,
            "api_calls_used": api_used,
            "exhausted": exhausted,
            "exhausted_reason": exhausted_reason,
        }

    # --- Core Methods ---

    def init(self, reset: bool = False) -> None:
        """
        Initialize a new experiment segment.

        Args:
            reset: If True, start completely fresh. If False, continue existing.
        """
        next_segment = self._current_segment + 1 if self._total_runs > 0 else 0
        if reset:
            self._runs.clear()
            self._current_segment = next_segment
            self._current_run_index = 0
            self._total_runs = 0
            self._baseline_metric = None
            self._best_metric = None
            self._confidence = None
            self._pending = None
            self._initialized = False
            self._started_at = None
            self._ideas_popped = 0

        if self._initialized and not reset:
            raise ValueError("Already initialized. Use reset=True to start fresh.")

        # Write config entry; a configured budget is persisted additively so
        # resumed processes keep enforcing it (stateless CLI invocations).
        entry = self._config.to_dict()
        if self._budget is not None:
            self._started_at = time.time()
            entry["budget"] = self._budget.to_dict()
            entry["started_at"] = self._started_at
        self._append_results(entry)
        self._initialized = True
        from autoresearch.registry import register

        register(self._cwd, self._config.name, self._config.metric_name)

    def run(
        self,
        command: str,
        timeout: int | None = None,
        env: dict[str, str] | None = None,
    ) -> ExecutionResult:
        """
        Run a benchmark command and capture metrics.

        Outputs METRIC name=value lines from stdout/stderr.
        The primary metric must match config.metric_name.

        Args:
            command: Shell command to execute.
            timeout: Override default timeout in seconds.
            env: Additional environment variables.

        Returns:
            ExecutionResult with parsed metrics.

        Raises:
            RuntimeError: If experiment not initialized.
            RuntimeError: If a pending run exists (call log() first).
        """
        if not self._initialized:
            raise RuntimeError("Not initialized. Call init() first.")
        if self._pending is not None:
            raise RuntimeError("Pending run exists. Call log() first.")

        # Circuit breaker: a new run must not start once the budget is gone.
        self._check_budget()

        timeout = timeout or self._timeout
        result = self._runner.execute(command, timeout=timeout, cwd=self._cwd, env=env)

        exit_code = result.exit_code
        timed_out = result.timed_out
        stdout = result.stdout
        stderr = result.stderr
        passed = result.passed
        crashed = result.crashed

        result = ExecutionResult(
            command=command,
            exit_code=exit_code,
            duration_seconds=result.duration_seconds,
            passed=passed,
            crashed=crashed,
            timed_out=timed_out,
            stdout=stdout,
            stderr=stderr,
        )

        # Parse metrics
        metrics = parse_metric_lines(result.combined_output)
        primary = metrics.get(self._config.metric_name, 0.0)
        has_primary = self._config.metric_name in metrics

        if timed_out or not passed:
            status = RunStatus.CRASH
        elif not has_primary:
            # A passed run that reported no primary metric must not pollute
            # the experiment with a silent 0.0 (P-3): mark it explicitly.
            status = RunStatus.NO_METRIC
        else:
            status = RunStatus.PENDING

        # Get git commit if available
        commit = self._get_git_commit()

        run = Run(
            run=self._current_run_index + 1,
            commit=commit,
            metric=primary,
            metrics=metrics,
            status=status,
            baseline=self._current_run_index == 0,
            description="",
            timestamp=datetime.now(timezone.utc).timestamp(),
            segment=self._current_segment,
            confidence=None,
            agent=self._agent,
        )

        self._pending = run
        self._persist_pending(run)
        return result

    def log(
        self,
        description: str = "",
        status: Literal["keep", "discard", "crash"] | None = None,
        metric: float | None = None,
        commit: str | None = None,
    ) -> Run:
        """
        Log the pending run result.

        Args:
            description: What was changed in this run.
            status: "keep", "discard", or "crash". Defaults to "keep" if passed.
            metric: Override the primary metric value.
            commit: Override the git commit hash.

        Returns:
            The logged Run.

        Raises:
            RuntimeError: If no pending run exists.
        """
        if self._pending is None:
            raise RuntimeError("No pending run. Call run() first.")

        run = self._pending
        self._pending = None
        self._clear_pending()

        # Resolve the final status: explicit status wins; otherwise keep a
        # pending (passed) run as KEEP and preserve CRASH as-is.
        final_status = (
            RunStatus(status)
            if status is not None
            else (RunStatus.KEEP if run.status == RunStatus.PENDING else run.status)
        )
        final_description = description or (
            "No description" if final_status == RunStatus.KEEP else ""
        )
        run = Run(
            run=run.run,
            commit=commit or run.commit,
            metric=metric if metric is not None else run.metric,
            metrics=run.metrics,
            status=final_status,
            baseline=run.baseline,
            description=final_description,
            timestamp=run.timestamp,
            segment=run.segment,
            confidence=run.confidence,
            agent=run.agent,
        )

        # Update indices
        self._current_run_index += 1
        self._total_runs += 1

        # Track baseline and best
        if run.baseline or self._baseline_metric is None:
            self._baseline_metric = run.metric

        if (
            run.status == RunStatus.KEEP
            and run.metric > 0
            and (self._best_metric is None or self._is_better(run.metric, self._best_metric))
        ):
            self._best_metric = run.metric

        # Compute confidence
        self._confidence = self._compute_confidence()

        # Store and persist
        self._runs.append(run)
        self._append_results(run.to_dict())
        self._update_checkpoint()

        return run

    def discard_with_idea(self, description: str, idea: str) -> Run:
        """
        Log a discarded run with an idea for future exploration.

        The failed path gets appended to autoresearch.ideas.md.

        Args:
            description: What was tried.
            idea: Idea for a different approach.

        Returns:
            The discarded Run.
        """
        self._append_idea(idea)
        return self.log(description=description, status="discard")

    def add_learning(self, learning: str) -> None:
        """
        Record a lesson learned in autoresearch.learnings.md.

        Learnings are outcomes ("what worked"), distinct from ideas ("what
        to try next") which live in the ideas backlog. Exact duplicates
        are skipped.

        Args:
            learning: The lesson learned.
        """
        learning = learning.strip()
        if not learning:
            return
        path = self._cwd / self.LEARNINGS_FILE
        existing = path.read_text() if path.exists() else ""
        if learning in existing:
            return
        with open(path, "a") as f:
            f.write(f"- {learning}\n")

    def list_learnings(self) -> list[str]:
        """Return the learnings log entries, oldest first."""
        path = self._cwd / self.LEARNINGS_FILE
        if not path.exists():
            return []
        return [
            line.strip()[2:]
            for line in path.read_text().splitlines()
            if line.strip().startswith("- ")
        ]

    def pop_idea(self) -> str | None:
        """
        Pop the oldest idea from the backlog (closes discard → retry).

        The popped idea is the suggested hypothesis for the next run; the
        pop count feeds the kaizen idea→keep conversion rate.

        Returns:
            The idea text, or None when the backlog is empty.
        """
        path = self._cwd / self.IDEAS_FILE
        idea: str | None = None
        with self._locked():
            if not path.exists():
                return None
            lines = path.read_text().splitlines()
            index = next((i for i, line in enumerate(lines) if line.strip().startswith("- ")), None)
            if index is None:
                return None
            idea = lines[index].strip()[2:].strip()
            remaining = lines[:index] + lines[index + 1 :]
            path.write_text("\n".join(remaining) + ("\n" if remaining else ""))
        self._ideas_popped += 1
        self._update_checkpoint()
        return idea

    def cycle_summary(self) -> list[dict[str, Any]]:
        """
        Group runs into explicit PDCA cycles: one cycle per segment.

        Plan = experiment config, Do = runs in the segment, Check =
        confidence (MAD noise floor), Act = keep/discard verdict.
        """
        cycles: list[dict[str, Any]] = []
        for segment in sorted({r.segment for r in self._runs}):
            segment_runs = [r for r in self._runs if r.segment == segment]
            keeps = [r for r in segment_runs if r.status == RunStatus.KEEP]
            improvement_keeps = [r for r in keeps if not r.baseline]
            discards = [r for r in segment_runs if r.status == RunStatus.DISCARD]
            confidence = compute_confidence(
                [{"metric": r.metric, "status": r.status.value} for r in segment_runs],
                self._config.best_direction.value,
            )
            baseline_metric = segment_runs[0].metric
            best_metric = self._best_keep_metric(segment_runs)
            delta = self._delta_vs_baseline(baseline_metric, best_metric)
            cycles.append(
                {
                    "cycle": segment,
                    "plan": {
                        "name": self._config.name,
                        "metric": self._config.metric_name,
                        "direction": self._config.best_direction.value,
                    },
                    "runs": len(segment_runs),
                    "keeps": len(keeps),
                    "keeps_improvement": len(improvement_keeps),
                    "discards": len(discards),
                    "baseline_metric": baseline_metric,
                    "best_metric": best_metric,
                    "delta": delta,
                    "confidence": confidence,
                    "act": "kept-improvement" if improvement_keeps else "no-improvement",
                }
            )
        return cycles

    def get_kaizen(self) -> dict[str, Any]:
        """
        Kaizen scorecard: Δ best per segment plus the idea→keep rate.

        keeps_total counts improvement keeps (baseline runs excluded);
        ideas_to_keeps_rate relates converted ideas to improvement keeps.
        """
        cycles = self.cycle_summary()
        keeps_total = sum(c["keeps_improvement"] for c in cycles)
        total_runs = len(self._runs)
        popped = self._ideas_popped
        return {
            "segments": [
                {
                    "segment": c["cycle"],
                    "runs": c["runs"],
                    "keeps": c["keeps"],
                    "discards": c["discards"],
                    "baseline_metric": c["baseline_metric"],
                    "best_metric": c["best_metric"],
                    "delta": c["delta"],
                    "confidence": c["confidence"],
                }
                for c in cycles
            ],
            "keeps_total": keeps_total,
            "total_runs": total_runs,
            "keep_rate": (keeps_total / total_runs) if total_runs else None,
            "ideas_popped": popped,
            "ideas_backlog": self._count_ideas(),
            "ideas_to_keeps_rate": (keeps_total / popped) if popped else None,
        }

    def reset(self) -> None:
        """Reset to a fresh experiment."""
        self.init(reset=True)

    def get_best_run(self, segment: int | None = None) -> Run | None:
        """Get the best kept run, optionally filtered by segment."""
        runs = self._runs
        if segment is not None:
            runs = [r for r in runs if r.segment == segment]
        if not runs:
            return None

        kept = [r for r in runs if r.status == RunStatus.KEEP]
        candidates = kept if kept else runs

        best = candidates[0]
        for r in candidates[1:]:
            if self._is_better(r.metric, best.metric):
                best = r
        return best

    def get_status(self) -> dict[str, Any]:
        """Get a snapshot of the current experiment state."""
        return {
            "name": self._config.name,
            "metric_name": self._config.metric_name,
            "metric_unit": self._config.metric_unit,
            "best_direction": self._config.best_direction.value,
            "segment": self._current_segment,
            "runs_in_segment": self._current_run_index,
            "total_runs": self._total_runs,
            "baseline_metric": self._baseline_metric,
            "best_metric": self._best_metric,
            "confidence": self._confidence,
            "has_pending": self._pending is not None,
            "initialized": self._initialized,
            "budget": self.budget_status(),
            "kaizen": self.get_kaizen(),
            "last_run": self._runs[-1].to_dict() if self._runs else None,
        }

    # --- Internal ---

    def _check_budget(self) -> None:
        """Circuit breaker: refuse a new run when the budget is exhausted.

        The guard fires before executing a run; logging the last pending
        result stays allowed so no data is lost. Limits are checked in a
        fixed order (iterations, wall clock, API calls) so combined budgets
        report the first limit hit.
        """
        budget = self._budget
        if budget is None:
            return
        if budget.max_iterations is not None and self._current_run_index >= budget.max_iterations:
            raise BudgetExhaustedError(
                "max_iterations",
                f"Budget exhausted: max_iterations={budget.max_iterations} reached "
                f"({self._current_run_index} runs in current segment).",
            )
        if budget.max_wall_clock_seconds is not None and self._started_at is not None:
            elapsed = time.time() - self._started_at
            if elapsed >= budget.max_wall_clock_seconds:
                raise BudgetExhaustedError(
                    "wall_clock",
                    f"Budget exhausted: wall clock {elapsed:.0f}s >= "
                    f"max_wall_clock_seconds={budget.max_wall_clock_seconds}.",
                )
        if budget.max_api_calls is not None:
            used = self._api_calls_used() if self._api_calls_used else self._current_run_index
            if used >= budget.max_api_calls:
                raise BudgetExhaustedError(
                    "api_calls",
                    f"Budget exhausted: {used} API calls >= max_api_calls={budget.max_api_calls}.",
                )

    @contextmanager
    def _locked(self):
        """Exclusive inter-process lock around state mutations (fcntl).

        Multiple agents sharing one experiment directory interleave appends
        and pending read-modify-write; the lock keeps those atomic.
        """
        lock_path = self._cwd / self.LOCK_FILE
        with open(lock_path, "a") as lock_file:
            fcntl.flock(lock_file, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock_file, fcntl.LOCK_UN)

    def _pending_path(self) -> Path:
        """Pending file for this agent; agentless runs keep the legacy name."""
        if self._agent:
            return self._cwd / f".autoresearch.pending.{self._agent}.json"
        return self._cwd / ".autoresearch.pending.json"

    def _is_better(self, current: float, best: float) -> bool:
        return current < best if self._config.best_direction == Direction.LOWER else current > best

    def _best_keep_metric(self, runs: list[Run]) -> float | None:
        """Best kept metric among runs (>0 guard, direction-aware)."""
        best: float | None = None
        for r in runs:
            if r.status != RunStatus.KEEP or r.metric <= 0:
                continue
            if best is None or self._is_better(r.metric, best):
                best = r.metric
        return best

    def _delta_vs_baseline(self, baseline: float, best: float | None) -> float | None:
        """Improvement delta, positive means better in the configured direction."""
        if best is None:
            return None
        if self._config.best_direction == Direction.LOWER:
            return baseline - best
        return best - baseline

    def _count_ideas(self) -> int:
        path = self._cwd / self.IDEAS_FILE
        if not path.exists():
            return 0
        return sum(1 for line in path.read_text().splitlines() if line.strip().startswith("- "))

    def _compute_confidence(self) -> float | None:
        confidence_runs = [
            {"metric": r.metric, "status": r.status.value}
            for r in self._runs
            if r.segment == self._current_segment
        ]
        return compute_confidence(confidence_runs, self._config.best_direction.value)

    def _get_git_commit(self) -> str:
        try:
            result = subprocess.run(
                ["git", "rev-parse", "--short", "HEAD"],
                capture_output=True,
                text=True,
                cwd=str(self._cwd),
                timeout=5,
                check=False,  # missing git repo is a valid outcome ("")
            )
            if result.returncode == 0:
                return result.stdout.strip()
        except (subprocess.TimeoutExpired, FileNotFoundError):
            pass
        return ""

    def _append_results(self, entry: dict[str, Any]) -> None:
        path = self._cwd / self.RESULTS_LOG
        with self._locked(), open(path, "a") as f:
            f.write(json.dumps(entry) + "\n")

    def _append_idea(self, idea: str) -> None:
        """Append an idea to the backlog, skipping exact duplicates."""
        idea = idea.strip()
        if not idea:
            return
        path = self._cwd / self.IDEAS_FILE
        existing = path.read_text() if path.exists() else ""
        if idea in existing:
            return
        with open(path, "a") as f:
            f.write(f"- {idea}\n")

    def generate_report(self) -> str:
        """
        Render the experiment session as a Markdown document.

        Mirrors the OpenClaw AutoResearch plugin's autoresearch.md format.

        Raises:
            RuntimeError: If experiment not initialized.
        """
        if not self._initialized:
            raise RuntimeError("Not initialized. Call init() first.")

        unit_part = f"{self._config.metric_unit}, " if self._config.metric_unit else ""
        direction = f"{self._config.best_direction.value} is better"
        lines = [
            f"# Autoresearch: {self._config.name or 'experiment'}",
            "",
            "## Metrics",
            f"- **Primary**: {self._config.metric_name} ({unit_part}{direction})",
            "",
            "## Summary",
            f"- Total runs: {self._total_runs} (segment {self._current_segment})",
            f"- Baseline: {self._baseline_metric} | Best: {self._best_metric}",
            f"- {describe_confidence(self._confidence)}",
            "",
            "## What's Been Tried",
        ]
        for r in self._runs:
            metric = f"{r.metric:.2f}" if isinstance(r.metric, (int, float)) else r.metric
            lines.append(f"- #{r.run} {r.status.value} {metric} {r.commit} — {r.description}")

        lines.append("")
        lines.append("## Cycles (PDCA)")
        for c in self.cycle_summary():
            best_part = (
                f"best {c['best_metric']:.2f} vs baseline {c['baseline_metric']:.2f}"
                if c["best_metric"] is not None
                else "no kept improvement"
            )
            lines.append(
                f"- Cycle {c['cycle']}: {c['runs']} runs | "
                f"Check: {describe_confidence(c['confidence'])} | "
                f"Act: {c['act']} ({best_part})"
            )
        return "\n".join(lines) + "\n"

    def _update_checkpoint(self) -> None:
        path = self._cwd / self.CHECKPOINT_FILE
        checkpoint = {
            "name": self._config.name,
            "metric_name": self._config.metric_name,
            "metric_unit": self._config.metric_unit,
            "best_direction": self._config.best_direction.value,
            "segment": self._current_segment,
            "total_runs": self._total_runs,
            "baseline_metric": self._baseline_metric,
            "best_metric": self._best_metric,
            "confidence": self._confidence,
            "ideas_popped": self._ideas_popped,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        with open(path, "w") as f:
            json.dump(checkpoint, f, indent=2)

    def _load_kaizen_state(self) -> None:
        """Restore the kaizen idea-pop counter from the checkpoint (additive)."""
        path = self._cwd / self.CHECKPOINT_FILE
        try:
            data = json.loads(path.read_text())
            self._ideas_popped = int(data.get("ideas_popped", 0))
        except (OSError, json.JSONDecodeError, TypeError, ValueError):
            self._ideas_popped = 0

    def _persist_pending(self, run: Run) -> None:
        path = self._pending_path()
        with self._locked(), open(path, "w") as f:
            json.dump(run.to_dict(), f, indent=2)

    def _clear_pending(self) -> None:
        path = self._pending_path()
        with self._locked():
            if path.exists():
                path.unlink()

    def _load_state(self) -> None:
        """Load existing state from results log and checkpoint."""
        results_path = self._cwd / self.RESULTS_LOG
        if not results_path.exists():
            return

        loaded_segment = 0
        with open(results_path) as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                except json.JSONDecodeError:
                    continue

                # PDCA cycle boundary: every config entry that follows runs
                # starts a new segment. Segments are recomputed from config
                # positions at load time (the stored per-run value predates
                # explicit cycles and can be stale after a reset).
                if entry.get("type") == "config":
                    # Restore config from the file regardless of whether a
                    # name was persisted: unnamed experiments must resume
                    # with the same metric/direction they were created with,
                    # not with whatever the new constructor call passed.
                    self._config = ExperimentConfig(
                        name=entry.get("name") or self._config.name,
                        metric_name=entry.get("metricName", self._config.metric_name),
                        metric_unit=entry.get("metricUnit", self._config.metric_unit),
                        best_direction=Direction(
                            entry.get("bestDirection", self._config.best_direction.value)
                        ),
                        secondary_metrics=self._config.secondary_metrics,
                        files_in_scope=self._config.files_in_scope,
                        off_limits=self._config.off_limits,
                        constraints=self._config.constraints,
                    )
                    # Budget fields are additive: entries without them keep
                    # whatever the constructor provided.
                    loaded_budget = Budget.from_dict(entry.get("budget"))
                    if loaded_budget is not None:
                        self._budget = loaded_budget
                    if "started_at" in entry:
                        self._started_at = entry["started_at"]
                    if self._total_runs > 0:
                        loaded_segment += 1
                    self._current_segment = loaded_segment
                    self._current_run_index = 0
                    self._baseline_metric = None
                    self._best_metric = None
                    self._confidence = None
                    self._initialized = True
                    continue

                metric_val = entry.get("metric")
                if not isinstance(metric_val, (int, float)):
                    continue

                self._total_runs += 1
                self._current_run_index += 1
                is_baseline = entry.get("baseline", False) or self._current_run_index == 1

                run = Run(
                    run=entry.get("run", self._current_run_index),
                    commit=entry.get("commit", ""),
                    metric=float(metric_val),
                    metrics=entry.get("metrics", {}),
                    status=RunStatus(entry.get("status", "keep")),
                    baseline=is_baseline,
                    description=entry.get("description", ""),
                    timestamp=entry.get("timestamp", 0),
                    segment=loaded_segment,
                    confidence=entry.get("confidence"),
                    agent=entry.get("agent"),
                )

                self._runs.append(run)

                if self._baseline_metric is None:
                    self._baseline_metric = run.metric

                if (
                    run.status == RunStatus.KEEP
                    and run.metric > 0
                    and (
                        self._best_metric is None or self._is_better(run.metric, self._best_metric)
                    )
                ):
                    self._best_metric = run.metric

            self._confidence = self._compute_confidence()
        self._load_kaizen_state()
        # Load pending run if exists
        self._load_pending()

    def _load_pending(self) -> None:
        path = self._pending_path()
        if not path.exists():
            return
        try:
            with open(path) as f:
                data = json.load(f)
            self._pending = Run(
                run=data.get("run", 0),
                commit=data.get("commit", ""),
                metric=data.get("metric", 0),
                metrics=data.get("metrics", {}),
                status=RunStatus(data.get("status", "pending")),
                baseline=data.get("baseline", False),
                description=data.get("description", ""),
                timestamp=data.get("timestamp", 0),
                segment=data.get("segment", self._current_segment),
                confidence=data.get("confidence"),
                agent=data.get("agent"),
            )
        except (json.JSONDecodeError, KeyError):
            pass
