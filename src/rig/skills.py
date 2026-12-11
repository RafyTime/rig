"""Run the active checkout's skills engine, as the chezmoi after-hook does."""

import os
from typing import Annotated

import typer

from rig import chezmoi, release
from rig.report import fail

app = typer.Typer(
    help="Sync and update skills from the active Rig checkout.",
    no_args_is_help=True,
)

SET_UP = "Set up Rig with `rig init` and try again."


def run_engine(command: str, *flags: str) -> int:
    """Run `skills.py <command>` from chezmoi's working tree against its destination."""
    name = f"skills {command}"
    # Check chezmoi before uv so a bare device reports chezmoi first, and uv before running chezmoi.
    chezmoi.find(name, "chezmoi")
    uv = chezmoi.find(name, "uv")
    checkout = chezmoi.inspect(name)
    engine = checkout.working_tree / "agents" / "skills.py"
    if not engine.is_file():
        raise chezmoi.ChezmoiError(
            f"rig {name} could not find the active Rig checkout "
            f"(no skills engine at {engine}). {SET_UP}"
        )
    # The engine prints emoji; keep them intact when output is redirected on Windows.
    environment = dict(os.environ, PYTHONIOENCODING="utf-8")
    argv = [
        uv,
        "run",
        "--script",
        str(engine),
        command,
        "--home",
        str(checkout.dest_dir),
        *flags,
    ]
    return chezmoi.exit_code(name, "uv", argv, env=environment)


def delegate_to_engine(command: str, flags: list[str]) -> None:
    release.notify()
    try:
        code = run_engine(command, *flags)
    except (chezmoi.DependencyError, chezmoi.ChezmoiError) as error:
        fail(error)
    raise typer.Exit(code)


@app.command()
def sync(
    dry_run: Annotated[
        bool,
        typer.Option("--dry-run", help="Plan changes without downloads or writes."),
    ] = False,
    adopt_existing: Annotated[
        bool,
        typer.Option(
            "--adopt-existing",
            help="Adopt matching existing installs, or transfer ownership to an "
            "identical custom skill.",
        ),
    ] = False,
) -> None:
    """Install missing selections and refresh custom skills; keep downloaded versions."""
    flags = []
    if dry_run:
        flags.append("--dry-run")
    if adopt_existing:
        flags.append("--adopt-existing")
    delegate_to_engine("sync", flags)


@app.command()
def update(
    skills: Annotated[
        list[str] | None,
        typer.Argument(
            help="Optional selected skill names to refresh (defaults to all)."
        ),
    ] = None,
    dry_run: Annotated[
        bool,
        typer.Option(
            "--dry-run", help="Check upstream without modifying installed copies."
        ),
    ] = False,
) -> None:
    """Refresh selected downloaded skills from upstream."""
    flags = ["--dry-run"] if dry_run else []
    if skills:
        flags.extend(["--", *skills])
    delegate_to_engine("update", flags)
