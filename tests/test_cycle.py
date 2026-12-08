"""Tests for the explicit PDCA cycle, kaizen scorecard and learnings (E2).

One experiment segment is one PDCA cycle: Plan = experiment config,
Do = runs in the segment, Check = confidence (MAD), Act = keep/discard
verdicts. The kaizen scorecard turns the run log into a continuous
improvement measure: delta-best per segment plus the idea→keep rate.
"""

import json
from pathlib import Path

import pytest
from click.testing import CliRunner

from autoresearch import AutoResearch
from autoresearch.cli import main


@pytest.fixture()
def runner():
    return CliRunner()


def _run_and_log(ar: AutoResearch, value: int, description: str) -> None:
    ar.run(f'echo "METRIC score={value}"')
    ar.log(description)


def _two_segment_experiment(tmp_path: Path) -> AutoResearch:
    """Segment 0: baseline 100, keep 90. Segment 1: baseline 95, keep 85."""
    ar = AutoResearch(name="pdca", metric="score", direction="lower", cwd=tmp_path)
    ar.init()
    _run_and_log(ar, 100, "baseline")
    _run_and_log(ar, 90, "improvement one")
    # A reload-then-reset starts segment 1 (config entry after runs).
    reloaded = AutoResearch(cwd=tmp_path)
    reloaded.reset()
    _run_and_log(reloaded, 95, "segment two baseline")
    _run_and_log(reloaded, 85, "improvement two")
    return AutoResearch(cwd=tmp_path)  # reload: segments assigned correctly


class TestLearnings:
    def test_add_learning_appends_with_dedup(self, tmp_path):
        ar = AutoResearch(name="l", metric="score", cwd=tmp_path)
        ar.add_learning("caching cut latency in half")
        ar.add_learning("caching cut latency in half")  # duplicate
        ar.add_learning("always measure before optimizing")
        content = (tmp_path / "autoresearch.learnings.md").read_text()
        assert content.count("caching cut latency in half") == 1
        assert "always measure before optimizing" in content

    def test_log_learning_flag_writes_learnings(self, runner, tmp_path):
        runner.invoke(main, ["init", "-n", "l", "-m", "score", "--cwd", str(tmp_path)])
        runner.invoke(main, ["run", "-c", 'echo "METRIC score=100"', "--cwd", str(tmp_path)])
        result = runner.invoke(
            main,
            ["log", "-d", "baseline", "--learning", "baseline noise is ±2", "--cwd", str(tmp_path)],
        )
        assert result.exit_code == 0
        content = (tmp_path / "autoresearch.learnings.md").read_text()
        assert "baseline noise is ±2" in content

    def test_learnings_cli_lists_entries(self, runner, tmp_path):
        ar = AutoResearch(name="l", metric="score", cwd=tmp_path)
        ar.add_learning("first lesson")
        ar.add_learning("second lesson")

        plain = runner.invoke(main, ["learnings", "--cwd", str(tmp_path)])
        assert plain.exit_code == 0
        assert "first lesson" in plain.output

        as_json = runner.invoke(main, ["learnings", "--json", "--cwd", str(tmp_path)])
        payload = json.loads(as_json.output)
        assert payload["count"] == 2
        assert payload["learnings"] == ["first lesson", "second lesson"]

    def test_learnings_empty(self, runner, tmp_path):
        as_json = runner.invoke(main, ["learnings", "--json", "--cwd", str(tmp_path)])
        payload = json.loads(as_json.output)
        assert payload == {"learnings": [], "count": 0}


class TestPopIdea:
    def test_pop_returns_oldest_and_removes_it(self, tmp_path):
        ar = AutoResearch(name="p", metric="score", cwd=tmp_path)
        ar._append_idea("first idea")
        ar._append_idea("second idea")

        popped = ar.pop_idea()
        assert popped == "first idea"
        remaining = (tmp_path / ar.IDEAS_FILE).read_text()
        assert "first idea" not in remaining
        assert "second idea" in remaining

    def test_pop_on_empty_backlog_returns_none(self, tmp_path):
        ar = AutoResearch(name="p", metric="score", cwd=tmp_path)
        assert ar.pop_idea() is None

    def test_popped_count_survives_reload(self, tmp_path):
        ar = AutoResearch(name="p", metric="score", cwd=tmp_path)
        ar.init()
        ar._append_idea("an idea")
        ar.pop_idea()

        resumed = AutoResearch(cwd=tmp_path)
        assert resumed.get_kaizen()["ideas_popped"] == 1


class TestKaizenScorecard:
    def test_delta_best_per_segment(self, tmp_path):
        ar = _two_segment_experiment(tmp_path)
        kaizen = ar.get_kaizen()
        assert [s["segment"] for s in kaizen["segments"]] == [0, 1]
        assert kaizen["segments"][0]["delta"] == pytest.approx(10.0)  # 100 -> 90
        assert kaizen["segments"][1]["delta"] == pytest.approx(10.0)  # 95 -> 85

    def test_delta_respects_higher_direction(self, tmp_path):
        ar = AutoResearch(name="k", metric="score", direction="higher", cwd=tmp_path)
        ar.init()
        _run_and_log(ar, 100, "baseline")
        _run_and_log(ar, 120, "improvement")
        kaizen = AutoResearch(cwd=tmp_path).get_kaizen()
        assert kaizen["segments"][0]["delta"] == pytest.approx(20.0)

    def test_keep_rate_excludes_baseline(self, tmp_path):
        ar = _two_segment_experiment(tmp_path)
        kaizen = ar.get_kaizen()
        assert kaizen["total_runs"] == 4
        assert kaizen["keeps_total"] == 2  # baseline keeps excluded
        assert kaizen["keep_rate"] == pytest.approx(0.5)

    def test_ideas_to_keeps_rate(self, tmp_path):
        ar = _two_segment_experiment(tmp_path)
        ar._append_idea("next big idea")
        ar.pop_idea()
        kaizen = ar.get_kaizen()
        assert kaizen["ideas_popped"] == 1
        assert kaizen["ideas_to_keeps_rate"] == pytest.approx(2.0)  # 2 keeps / 1 idea

    def test_empty_experiment_is_zeroed_not_crashing(self, tmp_path):
        ar = AutoResearch(name="k", metric="score", cwd=tmp_path)
        ar.init()
        kaizen = ar.get_kaizen()
        assert kaizen["segments"] == []
        assert kaizen["keeps_total"] == 0
        assert kaizen["keep_rate"] is None
        assert kaizen["ideas_to_keeps_rate"] is None

    def test_get_status_includes_kaizen_block(self, tmp_path):
        ar = _two_segment_experiment(tmp_path)
        assert ar.get_status()["kaizen"]["keeps_total"] == 2

    def test_cli_status_json_exposes_kaizen(self, runner, tmp_path):
        _two_segment_experiment(tmp_path)
        result = runner.invoke(main, ["status", "--json", "--cwd", str(tmp_path)])
        payload = json.loads(result.output)
        assert payload["kaizen"]["segments"][0]["delta"] == pytest.approx(10.0)


class TestCycleSummary:
    def test_cycles_group_runs_by_segment(self, tmp_path):
        ar = _two_segment_experiment(tmp_path)
        cycles = ar.cycle_summary()
        assert len(cycles) == 2
        assert cycles[0]["cycle"] == 0
        assert cycles[0]["runs"] == 2
        assert cycles[0]["keeps"] == 2
        assert cycles[0]["act"] == "kept-improvement"
        assert cycles[1]["cycle"] == 1
        assert cycles[1]["runs"] == 2
        assert cycles[1]["plan"]["metric"] == "score"

    def test_act_verdict_for_segment_without_keeps(self, tmp_path):
        ar = AutoResearch(name="c", metric="score", cwd=tmp_path)
        ar.init()
        _run_and_log(ar, 100, "baseline")
        ar.run('echo "METRIC score=110"')
        ar.log("tried, worse", status="discard")
        cycles = AutoResearch(cwd=tmp_path).cycle_summary()
        assert cycles[0]["act"] == "no-improvement"

    def test_report_groups_by_cycle(self, tmp_path):
        ar = _two_segment_experiment(tmp_path)
        report = ar.generate_report()
        assert "## Cycles (PDCA)" in report
        assert "Cycle 0" in report
        assert "Cycle 1" in report
        assert "Act:" in report

    def test_cli_cycle_json(self, runner, tmp_path):
        _two_segment_experiment(tmp_path)
        result = runner.invoke(main, ["cycle", "--json", "--cwd", str(tmp_path)])
        payload = json.loads(result.output)
        assert payload["count"] == 2
        assert payload["cycles"][0]["act"] == "kept-improvement"

    def test_cli_cycle_plain(self, runner, tmp_path):
        _two_segment_experiment(tmp_path)
        result = runner.invoke(main, ["cycle", "--cwd", str(tmp_path)])
        assert result.exit_code == 0
        assert "Cycle 0" in result.output

    def test_cli_cycle_empty_experiment(self, runner, tmp_path):
        runner.invoke(main, ["init", "-n", "c", "-m", "score", "--cwd", str(tmp_path)])
        result = runner.invoke(main, ["cycle", "--json", "--cwd", str(tmp_path)])
        payload = json.loads(result.output)
        assert payload == {"cycles": [], "count": 0}


class TestDiscardToKeepLoop:
    """Roadmap P2 AC: discard → ideas --next → run → keep, end to end."""

    def test_full_loop(self, runner, tmp_path):
        runner.invoke(main, ["init", "-n", "loop", "-m", "score", "--cwd", str(tmp_path)])
        runner.invoke(main, ["run", "-c", 'echo "METRIC score=100"', "--cwd", str(tmp_path)])
        runner.invoke(main, ["log", "-d", "baseline", "--cwd", str(tmp_path)])
        runner.invoke(main, ["run", "-c", 'echo "METRIC score=105"', "--cwd", str(tmp_path)])
        runner.invoke(
            main,
            [
                "log",
                "-d",
                "tried brute force",
                "--status",
                "discard",
                "--idea",
                "try caching",
                "--cwd",
                str(tmp_path),
            ],
        )

        nxt = runner.invoke(main, ["ideas", "--next", "--json", "--cwd", str(tmp_path)])
        payload = json.loads(nxt.output)
        assert payload["idea"] == "try caching"
        assert payload["remaining"] == 0

        # The popped idea becomes the hypothesis for the next (kept) run.
        runner.invoke(main, ["run", "-c", 'echo "METRIC score=80"', "--cwd", str(tmp_path)])
        runner.invoke(
            main,
            [
                "log",
                "-d",
                "applied: try caching",
                "--learning",
                "caching wins",
                "--cwd",
                str(tmp_path),
            ],
        )

        status = json.loads(
            runner.invoke(main, ["status", "--json", "--cwd", str(tmp_path)]).output
        )
        kaizen = status["kaizen"]
        assert kaizen["ideas_popped"] == 1
        assert kaizen["ideas_to_keeps_rate"] == pytest.approx(1.0)
        assert kaizen["segments"][0]["delta"] == pytest.approx(20.0)

        backlog = json.loads(
            runner.invoke(main, ["ideas", "--json", "--cwd", str(tmp_path)]).output
        )
        assert backlog["count"] == 0
