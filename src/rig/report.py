"""Report command outcomes and failures with consistent Rich formatting."""

from typing import NoReturn

import typer
from rich.console import Console
from rich.text import Text

from rig.skills import Action, ReconcileReport

# Rich drops styling when stdout or stderr is redirected, keeping scripted output plain.
output = Console(highlight=False, soft_wrap=True)
errors = Console(stderr=True, highlight=False, soft_wrap=True)

_DRY_LABELS: dict[Action, str] = {
    "would_install": "would install",
    "would_update": "would update",
    "would_adopt": "would adopt",
    "would_migrate": "would migrate",
}

_MUTATION_LABELS: dict[Action, str] = {
    "installed": "installed",
    "updated": "updated",
    "adopted": "adopted",
    "migrated": "migrated",
    "removed": "removed",
}


def fail(error: Exception) -> NoReturn:
    """Print `error` as a one-line recovery message and exit with status 1."""
    errors.print(Text.assemble(("Error: ", "bold red"), str(error)))
    raise typer.Exit(1) from None


def _outcome_line(
    label: str, style: str, skill: str, dest: str, detail: str | None = None
) -> Text:
    suffix = f" ({detail})" if detail else ""
    return Text.assemble("  ", (label, style), f" {skill}{dest}{suffix}")


def render_skills_report(
    report: ReconcileReport,
    *,
    out: Console = output,
    err: Console = errors,
) -> None:
    """Render a skills reconciliation report: results on stdout, errors on stderr."""
    stdout_lines: list[Text] = []
    stderr_lines: list[Text] = []

    for outcome in report.outcomes:
        dest = f" ({outcome.destination})" if outcome.destination != ".agents" else ""
        if outcome.action == "error":
            stderr_lines.append(
                Text.assemble(
                    ("error", "bold red"),
                    f" {outcome.skill}{dest}: {outcome.detail}",
                )
            )
            if outcome.diagnostics:
                for line in outcome.diagnostics.splitlines():
                    stderr_lines.append(Text(f"  {line}", style="dim"))
        elif outcome.action == "remove_pending":
            stdout_lines.append(
                _outcome_line("pending removal", "yellow", outcome.skill, dest)
            )
        elif outcome.action == "unverified":
            stdout_lines.append(
                _outcome_line(
                    "unverified", "yellow", outcome.skill, dest, outcome.detail
                )
            )
        elif report.dry_run and outcome.action in _DRY_LABELS:
            stdout_lines.append(
                _outcome_line(
                    _DRY_LABELS[outcome.action],
                    "cyan",
                    outcome.skill,
                    dest,
                    outcome.detail,
                )
            )
        elif not report.dry_run and outcome.action in _MUTATION_LABELS:
            stdout_lines.append(
                _outcome_line(
                    _MUTATION_LABELS[outcome.action], "green", outcome.skill, dest
                )
            )

    incomplete = len(report.failures)
    action = f"{report.command} plan" if report.dry_run else report.command
    count = len(report.selected)
    if incomplete:
        summary = Text.assemble(
            (f"Skills {action}: ", "bold yellow"),
            f"{count} selected across .agents and .claude; {incomplete} incomplete.",
        )
    elif not stdout_lines:
        summary = Text.assemble(
            (f"Skills {action}: ", "bold green"),
            f"{count} selected across .agents and .claude; up to date.",
        )
    else:
        summary_style = "bold cyan" if report.dry_run else "bold green"
        summary = Text.assemble(
            (f"Skills {action}: ", summary_style),
            f"{count} selected across .agents and .claude.",
        )

    out.print(summary)
    for line in stdout_lines:
        out.print(line)
    for line in stderr_lines:
        err.print(line)
