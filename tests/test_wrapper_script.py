"""Tests for the versioned autoresearch.sh wrapper template (E1).

The wrapper is the piece that kills the "INFRA declares a script that
does not exist" failure class: it validates lock, timeout, budget and
METRIC output on every benchmark invocation.
"""

import json
import subprocess
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
WRAPPER = REPO_ROOT / "templates" / "autoresearch.sh"


def run_wrapper(args: list[str], cwd: Path, timeout: float = 30.0) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", str(WRAPPER), *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,  # the wrapper's exit code is the assertion material
    )


class TestStaticContract:
    def test_wrapper_exists_and_is_executable(self):
        assert WRAPPER.exists()
        assert WRAPPER.stat().st_mode & 0o111, "wrapper template must be executable"

    def test_strict_mode_shebang(self):
        content = WRAPPER.read_text()
        assert content.startswith("#!/usr/bin/env bash")
        assert "set -euo pipefail" in content


class TestMetricValidation:
    def test_passes_when_metric_emitted(self, tmp_path):
        result = run_wrapper(["--", 'echo "METRIC score=42"'], cwd=tmp_path)
        assert result.returncode == 0, result.stderr
        assert "METRIC score=42" in result.stdout

    def test_fails_loudly_without_metric_lines(self, tmp_path):
        result = run_wrapper(["--", 'echo "all fine, no metrics"'], cwd=tmp_path)
        assert result.returncode != 0
        assert "METRIC" in result.stderr

    def test_fails_loudly_for_missing_script(self, tmp_path):
        """The failure class this wrapper exists to kill."""
        result = run_wrapper(["--", "/nonexistent/path/benchmark.sh"], cwd=tmp_path)
        assert result.returncode != 0
        assert result.stderr.strip(), "must explain the failure on stderr"


class TestLocking:
    def test_second_invocation_fails_fast_while_lock_held(self, tmp_path):
        import fcntl

        lock_path = tmp_path / ".autoresearch-wrapper.lock"
        with open(lock_path, "w") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            started = time.monotonic()
            result = run_wrapper(["--", 'echo "METRIC score=1"'], cwd=tmp_path)
            elapsed = time.monotonic() - started
        assert result.returncode != 0
        assert "lock" in result.stderr.lower()
        assert elapsed < 5, "must fail fast, not wait for the lock"


class TestTimeout:
    def test_kills_run_that_exceeds_timeout(self, tmp_path):
        started = time.monotonic()
        result = run_wrapper(["--timeout", "1", "--", "sleep 30"], cwd=tmp_path, timeout=15)
        elapsed = time.monotonic() - started
        assert result.returncode != 0
        assert elapsed < 10, "timeout must actually kill the command"
        assert "timeout" in result.stderr.lower()


class TestBudgetLoop:
    def test_runs_exactly_max_iterations(self, tmp_path):
        counter = tmp_path / "counter"
        result = run_wrapper(
            ["--max-iterations", "3", "--", f'echo "METRIC score=1"; echo run >> {counter}'],
            cwd=tmp_path,
        )
        assert result.returncode == 0, result.stderr
        assert counter.read_text().count("run") == 3

    def test_wall_clock_budget_stops_loop_cleanly(self, tmp_path):
        counter = tmp_path / "counter"
        result = run_wrapper(
            [
                "--max-iterations",
                "100",
                "--wall-clock",
                "2",
                "--",
                f'echo "METRIC score=1"; sleep 0.6; echo run >> {counter}',
            ],
            cwd=tmp_path,
            timeout=30,
        )
        assert result.returncode == 0
        runs = counter.read_text().count("run")
        assert runs >= 2, "budget must allow at least one completed iteration"
        assert runs < 100, "wall-clock budget must stop the loop"

    def test_budget_exhausted_before_first_iteration_fails(self, tmp_path):
        result = run_wrapper(
            ["--max-iterations", "0", "--", 'echo "METRIC score=1"'],
            cwd=tmp_path,
        )
        assert result.returncode != 0


class TestJsonMode:
    def test_json_summary_is_parseable(self, tmp_path):
        result = run_wrapper(["--json", "--", 'echo "METRIC score=7"'], cwd=tmp_path)
        assert result.returncode == 0, result.stderr
        lines = [line for line in result.stdout.splitlines() if line.startswith("{")]
        assert lines, "wrapper must print a JSON summary line in --json mode"
        payload = json.loads(lines[-1])
        assert payload["status"] == "ok"
        assert payload["iterations"] == 1

    def test_json_summary_reports_budget_exhausted(self, tmp_path):
        result = run_wrapper(
            [
                "--json",
                "--max-iterations",
                "100",
                "--wall-clock",
                "1",
                "--",
                'echo "METRIC score=1"; sleep 0.7',
            ],
            cwd=tmp_path,
            timeout=30,
        )
        assert result.returncode == 0
        lines = [line for line in result.stdout.splitlines() if line.startswith("{")]
        payload = json.loads(lines[-1])
        assert payload["status"] == "budget_exhausted"
        assert payload["iterations"] >= 1
