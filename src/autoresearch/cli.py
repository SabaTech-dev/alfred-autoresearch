"""CLI interface for AutoResearch SDK."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import click
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from autoresearch import AutoResearch, __version__

console = Console()


@click.group()
@click.version_option(version=__version__, prog_name="autoresearch")
def main() -> None:
    """AutoResearch — autonomous experiment loop CLI.

    Try ideas, keep what works, discard what doesn't, never stop.
    """


@main.command()
@click.option("--name", "-n", required=True, help="Experiment name")
@click.option("--metric", "-m", required=True, help="Primary metric name")
@click.option(
    "--direction",
    "-d",
    type=click.Choice(["lower", "higher"]),
    default="lower",
    help="Optimize direction (lower/higher is better)",
)
@click.option("--unit", "-u", default="", help="Metric unit (ms, s, bytes, etc.)")
@click.option("--reset", is_flag=True, help="Reset existing experiment")
@click.option(
    "--max-iterations",
    type=int,
    default=None,
    help="Budget: maximum runs in this experiment segment",
)
@click.option(
    "--budget-wall-clock",
    type=float,
    default=None,
    help="Budget: wall-clock cap in seconds for this experiment segment",
)
@click.option(
    "--budget-api-calls",
    type=int,
    default=None,
    help="Budget: maximum API calls (estimated from runs when no counter is injected)",
)
@click.option("--cwd", "-C", type=click.Path(exists=True), default=".", help="Working directory")
def init(
    name: str,
    metric: str,
    direction: str,
    unit: str,
    reset: bool,
    max_iterations: int | None,
    budget_wall_clock: float | None,
    budget_api_calls: int | None,
    cwd: str,
) -> None:
    """Initialize a new experiment."""
    from autoresearch.budget import Budget

    budget = Budget(
        max_iterations=max_iterations,
        max_wall_clock_seconds=budget_wall_clock,
        max_api_calls=budget_api_calls,
    )
    ar = AutoResearch(
        name=name,
        metric=metric,
        direction=direction,
        unit=unit,
        cwd=Path(cwd),
        budget=budget,
    )
    ar.init(reset=reset)
    console.print(f"[green]✓[/green] Experiment '{name}' initialized (direction: {direction})")
    console.print(f"  Metric: {metric} ({unit}) — {direction} is better")
    if budget.to_dict():
        console.print(f"  Budget: {budget.to_dict()}")
    console.print(f"  Results: {ar.cwd / ar.RESULTS_LOG}")


@main.command()
@click.option("--command", "-c", required=True, help="Benchmark command to run")
@click.option("--timeout", "-t", default=600, help="Timeout in seconds")
@click.option("--agent", "-a", default=None, help="Agent id isolating this run's pending state")
@click.option("--json", "as_json", is_flag=True, help="Machine-readable JSON output")
@click.option("--cwd", "-C", type=click.Path(exists=True), default=".", help="Working directory")
def run(command: str, timeout: int, agent: str | None, as_json: bool, cwd: str) -> None:
    """Run a benchmark command and capture metrics."""
    ar = AutoResearch(cwd=Path(cwd), agent=agent)
    if not ar.is_initialized:
        if as_json:
            click.echo(json.dumps({"error": "not_initialized"}))
        else:
            console.print("[red]✗[/red] Not initialized. Run 'autoresearch init' first.")
        sys.exit(1)

    if not as_json:
        console.print(f"[dim]Running: {command}[/dim]")

    from autoresearch.budget import BudgetExhaustedError

    try:
        result = ar.run(command, timeout=timeout)
    except BudgetExhaustedError as e:
        # Circuit breaker: a planned stop with explicit state, never a crash.
        payload = {
            "status": "budget_exhausted",
            "reason": e.reason,
            "detail": str(e),
            "budget": ar.budget_status(),
        }
        if as_json:
            click.echo(json.dumps(payload))
        else:
            console.print(f"[yellow]⏹ {e}[/yellow]")
            console.print("[dim]Budget exhausted — experiment stopped cleanly.[/dim]")
        return

    if as_json:
        from autoresearch.core.metrics import parse_metric_lines

        click.echo(
            json.dumps(
                {
                    "command": result.command,
                    "exit_code": result.exit_code,
                    "duration_seconds": result.duration_seconds,
                    "passed": result.passed,
                    "crashed": result.crashed,
                    "timed_out": result.timed_out,
                    "metrics": parse_metric_lines(result.combined_output),
                    "has_pending": ar.has_pending,
                }
            )
        )
        return

    if result.timed_out:
        console.print(f"[red]✗ Timed out after {result.duration_seconds:.1f}s[/red]")
    elif result.crashed:
        console.print(f"[red]✗ Crashed (exit code: {result.exit_code})[/red]")
    else:
        console.print(f"[green]✓ Passed in {result.duration_seconds:.1f}s[/green]")

    # Show metrics
    from autoresearch.core.metrics import parse_metric_lines

    metrics = parse_metric_lines(result.combined_output)
    if metrics:
        table = Table(title="Metrics")
        table.add_column("Name", style="cyan")
        table.add_column("Value", style="green")
        for name, value in metrics.items():
            table.add_row(name, f"{value:.2f}")
        console.print(table)

    # Show tail output
    if result.tail_output():
        console.print(Panel(result.tail_output(), title="Output (tail)", border_style="dim"))

    console.print("\n[yellow]→ Call 'autoresearch log' to record this run[/yellow]")


@main.command()
@click.option("--description", "-d", default="", help="What was changed")
@click.option(
    "--status",
    "-s",
    type=click.Choice(["keep", "discard", "crash"]),
    default=None,
    help="Run status (default: keep if passed)",
)
@click.option("--idea", "-i", default="", help="Idea for future (only with discard)")
@click.option(
    "--learning",
    "-l",
    default="",
    help="Lesson learned (recorded in the separate learnings log)",
)
@click.option("--agent", "-a", default=None, help="Agent id isolating this run's pending state")
@click.option("--json", "as_json", is_flag=True, help="Machine-readable JSON output")
@click.option("--cwd", "-C", type=click.Path(exists=True), default=".", help="Working directory")
def log(
    description: str,
    status: str | None,
    idea: str,
    learning: str,
    agent: str | None,
    as_json: bool,
    cwd: str,
) -> None:
    """Log the pending run result."""
    ar = AutoResearch(cwd=Path(cwd), agent=agent)
    if not ar.has_pending:
        if as_json:
            click.echo(json.dumps({"error": "no_pending_run"}))
            sys.exit(1)
        console.print("[red]✗ No pending run. Run 'autoresearch run' first.[/red]")
        sys.exit(1)

    if idea and status != "discard":
        console.print("[yellow]⚠ Idea only makes sense with --status discard[/yellow]")

    if status == "discard" and idea:
        logged = ar.discard_with_idea(description or "Discarded", idea)
    else:
        logged = ar.log(description=description, status=status)

    if learning:
        ar.add_learning(learning)

    if as_json:
        click.echo(json.dumps(logged.to_dict()))
        return

    emoji = {"keep": "✅", "discard": "❌", "crash": "💥"}.get(logged.status.value, "?")
    console.print(f"{emoji} Run #{logged.run} logged — {logged.status.value}")
    console.print(f"  Metric: {logged.metric:.2f} | Baseline: {ar.baseline_metric}")
    console.print(f"  Best: {ar.best_metric}")

    from autoresearch.core.confidence import describe_confidence

    console.print(f"  {describe_confidence(ar.confidence)}")


@main.command()
@click.option("--json", "as_json", is_flag=True, help="Output machine-readable JSON")
@click.option("--cwd", "-C", type=click.Path(exists=True), default=".", help="Working directory")
def status(cwd: str, as_json: bool) -> None:
    """Show experiment status."""
    ar = AutoResearch(cwd=Path(cwd))
    state = ar.get_status()

    if as_json:
        # Plain stdout, never colorized: agents parse this output (S5).
        click.echo(json.dumps(state))
        return

    if not state["initialized"]:
        console.print("[yellow]No active experiment.[/yellow]")
        return

    # Header
    panel_content = (
        f"[bold]{state['name']}[/bold]\n"
        f"Metric: {state['metric_name']} ({state['metric_unit']}) — {state['best_direction']} is better\n"
        f"Segment: {state['segment']} | Runs: {state['total_runs']} (this segment: {state['runs_in_segment']})"
    )
    console.print(Panel(panel_content, title="AutoResearch Status", border_style="blue"))

    # Metrics
    console.print(f"  Baseline:  {state['baseline_metric']}")
    console.print(f"  Best:      {state['best_metric']}")
    from autoresearch.core.confidence import describe_confidence

    console.print(f"  {describe_confidence(state['confidence'])}")

    if state["has_pending"]:
        console.print("  [yellow]⚠ Pending run exists (run 'autoresearch log')[/yellow]")

    # Recent runs
    recent = ar.runs[-10:]
    if recent:
        table = Table(title="Recent Runs")
        table.add_column("#", style="dim")
        table.add_column("Metric", style="cyan")
        table.add_column("Status", style="green")
        table.add_column("Description")
        for r in recent:
            emoji = {"keep": "✅", "discard": "❌", "crash": "💥"}.get(r.status.value, "?")
            table.add_row(
                str(r.run), f"{r.metric:.2f}", f"{emoji} {r.status.value}", r.description[:50]
            )
        console.print(table)


@main.command()
@click.option(
    "--next",
    "pop_next",
    is_flag=True,
    help="Pop the oldest idea as the suggested hypothesis for the next run",
)
@click.option("--cwd", "-C", type=click.Path(exists=True), default=".", help="Working directory")
@click.option("--json", "as_json", is_flag=True, help="Machine-readable JSON output")
def ideas(pop_next: bool, cwd: str, as_json: bool) -> None:
    """Show the ideas backlog (lessons from discarded experiments)."""
    ar = AutoResearch(cwd=Path(cwd))

    if pop_next:
        idea = ar.pop_idea()
        remaining = ar._count_ideas()
        if as_json:
            click.echo(
                json.dumps(
                    {
                        "idea": idea,
                        "suggested_hypothesis": f"Try: {idea}" if idea else None,
                        "remaining": remaining,
                    }
                )
            )
            return
        if idea is None:
            console.print("[dim]Backlog empty. Discard an experiment with --idea to grow it.[/dim]")
            return
        console.print(f"[yellow]→[/yellow] Next hypothesis: {idea}")
        console.print(f"  [dim]{remaining} idea(s) remaining in the backlog[/dim]")
        return

    ideas_path = ar.cwd / ar.IDEAS_FILE
    entries = []
    if ideas_path.exists():
        for line in ideas_path.read_text().splitlines():
            line = line.strip()
            if line.startswith("- "):
                entries.append(line[2:])

    if as_json:
        click.echo(json.dumps({"ideas": entries, "count": len(entries)}))
        return

    if not entries:
        console.print(
            "[dim]No ideas yet. Discard an experiment with --idea to grow the backlog.[/dim]"
        )
        return

    console.print(
        Panel(f"{len(entries)} idea(s) in the backlog", title="Ideas", border_style="yellow")
    )
    for i, idea in enumerate(entries, 1):
        console.print(f"  [yellow]{i}.[/yellow] {idea}")


@main.command()
@click.option("--cwd", "-C", type=click.Path(exists=True), default=".", help="Working directory")
@click.option("--json", "as_json", is_flag=True, help="Machine-readable JSON output")
def cycle(cwd: str, as_json: bool) -> None:
    """Group runs into explicit PDCA cycles (one cycle per segment)."""
    from autoresearch.core.confidence import describe_confidence

    ar = AutoResearch(cwd=Path(cwd))
    cycles = ar.cycle_summary()

    if as_json:
        click.echo(json.dumps({"cycles": cycles, "count": len(cycles)}))
        return

    if not cycles:
        console.print("[dim]No cycles yet. Run some experiments first.[/dim]")
        return

    for c in cycles:
        name = c["plan"]["name"] or "experiment"
        console.print(
            f"[bold]Cycle {c['cycle']}[/bold] — Plan: {name} "
            f"({c['plan']['metric']}, {c['plan']['direction']} is better)"
        )
        console.print(f"  Do: {c['runs']} runs ({c['keeps']} keeps, {c['discards']} discards)")
        console.print(f"  Check: {describe_confidence(c['confidence'])}")
        best_part = (
            f"best {c['best_metric']:.2f} vs baseline {c['baseline_metric']:.2f}"
            if c["best_metric"] is not None
            else "no kept improvement"
        )
        console.print(f"  Act: {c['act']} ({best_part})")


@main.command()
@click.option("--cwd", "-C", type=click.Path(exists=True), default=".", help="Working directory")
@click.option("--json", "as_json", is_flag=True, help="Machine-readable JSON output")
def learnings(cwd: str, as_json: bool) -> None:
    """Show the learnings log (lessons learned, distinct from ideas)."""
    ar = AutoResearch(cwd=Path(cwd))
    entries = ar.list_learnings()

    if as_json:
        click.echo(json.dumps({"learnings": entries, "count": len(entries)}))
        return

    if not entries:
        console.print("[dim]No learnings yet. Record one with 'log --learning \"lesson\"'.[/dim]")
        return

    console.print(Panel(f"{len(entries)} learning(s)", title="Learnings", border_style="green"))
    for i, learning in enumerate(entries, 1):
        console.print(f"  [green]{i}.[/green] {learning}")


@main.command()
@click.option("--cwd", "-C", type=click.Path(exists=True), default=".", help="Working directory")
@click.option("--json", "as_json", is_flag=True, help="Machine-readable JSON output")
def report(cwd: str, as_json: bool) -> None:
    """Write the session report (autoresearch.md) from recorded runs."""
    ar = AutoResearch(cwd=Path(cwd))
    if not ar.is_initialized:
        if as_json:
            click.echo(json.dumps({"error": "not_initialized"}))
            sys.exit(1)
        console.print("[red]✗ Not initialized. Run 'autoresearch init' first.[/red]")
        sys.exit(1)

    report_path = ar.cwd / ar.SESSION_DOC
    report_path.write_text(ar.generate_report())
    if as_json:
        click.echo(json.dumps({"written": True, "path": str(report_path)}))
        return
    console.print(f"[green]✓[/green] Report written to {report_path}")


@main.command()
@click.option("--cwd", "-C", type=click.Path(exists=True), default=".", help="Working directory")
def experiments(cwd: str) -> None:
    """List known experiments from the optional registry."""
    from autoresearch.registry import list_experiments

    entries = list_experiments()
    if not entries:
        console.print("[dim]No registered experiments.[/dim]")
        return
    table = Table(title="Experiments")
    table.add_column("Name", style="cyan")
    table.add_column("Metric", style="green")
    table.add_column("Updated", style="dim")
    table.add_column("Directory", style="dim")
    for e in entries:
        table.add_row(
            e.get("name") or "-", e.get("metric_name") or "-", e.get("updated_at", ""), e["cwd"]
        )
    console.print(table)


@main.command()
@click.option("--cwd", "-C", type=click.Path(exists=True), default=".", help="Working directory")
def export(cwd: str) -> None:
    """Export experiment results as JSON."""
    ar = AutoResearch(cwd=Path(cwd))
    state = ar.get_status()
    state["runs"] = [r.to_dict() for r in ar.runs]
    click.echo(json.dumps(state))


@main.command()
@click.option("--cwd", "-C", type=click.Path(exists=True), default=".", help="Working directory")
@click.option("--force", is_flag=True, help="Reset without confirmation")
def reset(cwd: str, force: bool) -> None:
    """Reset the experiment."""
    if not force and not click.confirm("Reset all experiment data?"):
        return
    ar = AutoResearch(cwd=Path(cwd))
    ar.reset()
    console.print("[green]✓ Experiment reset.[/green]")


if __name__ == "__main__":
    main()
