"""Tests for the per-experiment budget guard (QW3).

The budget caps wall-clock time, iterations and API calls per experiment
segment. Exhaustion is an explicit circuit breaker, never a raw crash.
"""

import json
import time

import pytest
from click.testing import CliRunner

from autoresearch import AutoResearch
from autoresearch.budget import Budget, BudgetExhaustedError
from autoresearch.cli import main


@pytest.fixture()
def runner():
    return CliRunner()


def _log_run(ar: AutoResearch, description: str = "run") -> None:
    ar.run('echo "METRIC score=100"')
    ar.log(description)


class TestBudgetDataclass:
    def test_roundtrip(self):
        budget = Budget(max_iterations=5, max_wall_clock_seconds=120.5, max_api_calls=10)
        assert Budget.from_dict(budget.to_dict()) == budget

    def test_empty_budget(self):
        assert Budget().to_dict() == {}
        assert Budget.from_dict(None) is None

    def test_from_dict_ignores_unknown_keys(self):
        budget = Budget.from_dict({"max_iterations": 3, "future_field": 1})
        assert budget == Budget(max_iterations=3)


class TestMaxIterations:
    def test_stops_after_limit_with_explicit_error(self, tmp_path):
        ar = AutoResearch(name="b", metric="score", cwd=tmp_path, budget=Budget(max_iterations=2))
        ar.init()
        _log_run(ar, "one")
        _log_run(ar, "two")
        with pytest.raises(BudgetExhaustedError) as exc:
            ar.run('echo "METRIC score=90"')
        assert exc.value.reason == "max_iterations"

    def test_zero_budget_blocks_first_run(self, tmp_path):
        ar = AutoResearch(name="b", metric="score", cwd=tmp_path, budget=Budget(max_iterations=0))
        ar.init()
        with pytest.raises(BudgetExhaustedError) as exc:
            ar.run('echo "METRIC score=100"')
        assert exc.value.reason == "max_iterations"

    def test_log_still_allowed_when_exhausted(self, tmp_path):
        """The circuit breaker blocks new runs, not logging the last result."""
        ar = AutoResearch(name="b", metric="score", cwd=tmp_path, budget=Budget(max_iterations=1))
        ar.init()
        ar.run('echo "METRIC score=100"')
        run = ar.log("baseline")  # logging never consults the budget
        assert run.run == 1
        with pytest.raises(BudgetExhaustedError):
            ar.run('echo "METRIC score=90"')


class TestWallClock:
    def test_stops_when_elapsed_exceeds_budget(self, tmp_path):
        ar = AutoResearch(
            name="b", metric="score", cwd=tmp_path, budget=Budget(max_wall_clock_seconds=300)
        )
        ar.init()
        ar._started_at = time.time() - 400  # simulate an experiment started earlier
        with pytest.raises(BudgetExhaustedError) as exc:
            ar.run('echo "METRIC score=100"')
        assert exc.value.reason == "wall_clock"

    def test_within_budget_runs_normally(self, tmp_path):
        ar = AutoResearch(
            name="b", metric="score", cwd=tmp_path, budget=Budget(max_wall_clock_seconds=300)
        )
        ar.init()
        _log_run(ar)
        assert ar.budget_status()["exhausted"] is False


class TestApiCalls:
    def test_injected_counter_enforced(self, tmp_path):
        ar = AutoResearch(
            name="b",
            metric="score",
            cwd=tmp_path,
            budget=Budget(max_api_calls=5),
            api_calls_used=lambda: 10,  # caller-injected real counter
        )
        ar.init()
        with pytest.raises(BudgetExhaustedError) as exc:
            ar.run('echo "METRIC score=100"')
        assert exc.value.reason == "api_calls"

    def test_estimated_by_runs_without_counter(self, tmp_path):
        ar = AutoResearch(name="b", metric="score", cwd=tmp_path, budget=Budget(max_api_calls=2))
        ar.init()
        _log_run(ar, "one")  # call estimate: 0 -> allowed
        _log_run(ar, "two")  # call estimate: 1 -> allowed
        with pytest.raises(BudgetExhaustedError) as exc:
            ar.run('echo "METRIC score=90"')  # call estimate: 2 -> blocked
        assert exc.value.reason == "api_calls"


class TestCombinedLimits:
    def test_first_exhausted_limit_wins(self, tmp_path):
        ar = AutoResearch(name="b", metric="score", cwd=tmp_path, budget=Budget(max_iterations=0))
        ar.init()
        ar._started_at = time.time() - 999
        with pytest.raises(BudgetExhaustedError) as exc:
            ar.run('echo "METRIC score=100"')
        assert exc.value.reason == "max_iterations"


class TestNoBudget:
    def test_unlimited_by_default(self, tmp_path):
        ar = AutoResearch(name="b", metric="score", cwd=tmp_path)
        ar.init()
        _log_run(ar)
        _log_run(ar)
        status = ar.budget_status()
        assert status["configured"] is False
        assert status["exhausted"] is False


class TestBudgetStatusAndPersistence:
    def test_status_block_shape(self, tmp_path):
        ar = AutoResearch(
            name="b",
            metric="score",
            cwd=tmp_path,
            budget=Budget(max_iterations=4, max_wall_clock_seconds=600, max_api_calls=8),
        )
        ar.init()
        _log_run(ar)
        status = ar.budget_status()
        assert status["configured"] is True
        assert status["max_iterations"] == 4
        assert status["max_wall_clock_seconds"] == 600
        assert status["max_api_calls"] == 8
        assert status["iterations_used"] == 1
        assert status["wall_clock_elapsed_seconds"] >= 0
        assert status["exhausted"] is False
        assert status["exhausted_reason"] is None

    def test_budget_persisted_in_jsonl_and_restored(self, tmp_path):
        ar = AutoResearch(name="b", metric="score", cwd=tmp_path, budget=Budget(max_iterations=2))
        ar.init()
        lines = [
            json.loads(line)
            for line in (tmp_path / "autoresearch.results.jsonl").read_text().splitlines()
        ]
        config_entry = next(e for e in lines if e.get("type") == "config")
        assert config_entry["budget"]["max_iterations"] == 2
        assert isinstance(config_entry["started_at"], float)

        resumed = AutoResearch(cwd=tmp_path)  # no constructor budget: loaded from state
        assert resumed.budget_status()["configured"] is True
        assert resumed.budget_status()["max_iterations"] == 2
        resumed.run('echo "METRIC score=1"')
        resumed.log("a")
        resumed.run('echo "METRIC score=2"')
        resumed.log("b")
        with pytest.raises(BudgetExhaustedError) as exc:
            resumed.run('echo "METRIC score=3"')
        assert exc.value.reason == "max_iterations"

    def test_get_status_includes_budget(self, tmp_path):
        ar = AutoResearch(name="b", metric="score", cwd=tmp_path, budget=Budget(max_iterations=3))
        ar.init()
        assert ar.get_status()["budget"]["max_iterations"] == 3


class TestCliBudget:
    def test_init_flags_persist_budget(self, runner, tmp_path):
        result = runner.invoke(
            main,
            [
                "init",
                "-n",
                "budgeted",
                "-m",
                "score",
                "--max-iterations",
                "3",
                "--budget-wall-clock",
                "120",
                "--budget-api-calls",
                "6",
                "--cwd",
                str(tmp_path),
            ],
        )
        assert result.exit_code == 0
        lines = [
            json.loads(line)
            for line in (tmp_path / "autoresearch.results.jsonl").read_text().splitlines()
        ]
        config_entry = next(e for e in lines if e.get("type") == "config")
        assert config_entry["budget"] == {
            "max_iterations": 3,
            "max_wall_clock_seconds": 120.0,
            "max_api_calls": 6,
        }

    def test_run_reports_budget_exhausted_without_crash(self, runner, tmp_path):
        runner.invoke(
            main,
            ["init", "-n", "b", "-m", "score", "--max-iterations", "1", "--cwd", str(tmp_path)],
        )
        first = runner.invoke(
            main, ["run", "-c", 'echo "METRIC score=100"', "--cwd", str(tmp_path)]
        )
        assert first.exit_code == 0
        runner.invoke(main, ["log", "-d", "baseline", "--cwd", str(tmp_path)])

        second = runner.invoke(
            main,
            ["run", "-c", 'echo "METRIC score=90"', "--json", "--cwd", str(tmp_path)],
        )
        assert second.exit_code == 0  # planned stop, never a raw crash
        payload = json.loads(second.output)
        assert payload["status"] == "budget_exhausted"
        assert payload["reason"] in {"max_iterations", "api_calls"}

    def test_status_json_exposes_budget(self, runner, tmp_path):
        runner.invoke(
            main,
            ["init", "-n", "b", "-m", "score", "--max-iterations", "5", "--cwd", str(tmp_path)],
        )
        result = runner.invoke(main, ["status", "--json", "--cwd", str(tmp_path)])
        assert result.exit_code == 0
        payload = json.loads(result.output)
        assert payload["budget"]["configured"] is True
        assert payload["budget"]["max_iterations"] == 5
