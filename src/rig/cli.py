"""Command parsing and dispatch for the rig CLI."""

import shutil
from importlib.metadata import version
from typing import Annotated

import typer

from rig import bootstrap, chezmoi, release, tools
from rig import skills as skills_engine
from rig.report import errors, fail

app = typer.Typer(
    help="Manage your Rig setup across devices.",
    no_args_is_help=True,
    add_completion=False,
)
skills_app = typer.Typer(
    help="Sync and update skills from the active Rig checkout.",
    no_args_is_help=True,
)
app.add_typer(skills_app, name="skills")
self_app = typer.Typer(help="Manage the installed rig CLI.", no_args_is_help=True)
app.add_typer(self_app, name="self")


def show_release_notice() -> None:
    notice = release.check_notice()
    if notice is not None:
        errors.print(
            f"rig {notice.latest} is available (installed: {notice.current}). "
            "Run `rig self update` to upgrade."
        )


def show_version(value: bool) -> None:
    if value:
        typer.echo(f"rig {version('rig')}")
        raise typer.Exit()


@app.callback()
def root(
    _version: Annotated[
        bool,
        typer.Option(
            "--version",
            callback=show_version,
            is_eager=True,
            help="Show the installed rig version and exit.",
        ),
    ] = False,
) -> None:
    pass


def delegate(command: str, args: list[str], needs: tuple[tools.Tool, ...] = ()) -> None:
    show_release_notice()
    try:
        # Check chezmoi before extra hook tools so a bare device reports chezmoi first.
        executable = tools.find(command, "chezmoi")
        for tool in needs:
            tools.find(command, tool)
        code = chezmoi.run(command, *args, executable=executable)
    except tools.DependencyError as error:
        fail(error)
    raise typer.Exit(code)


# Extra arguments pass through to chezmoi, e.g. `rig diff --exclude scripts`.
PASSTHROUGH = {"allow_extra_args": True, "ignore_unknown_options": True}


@app.command(context_settings=PASSTHROUGH)
def diff(context: typer.Context) -> None:
    """Preview pending dotfile changes without writing anything."""
    delegate("diff", context.args)


@app.command(context_settings=PASSTHROUGH)
def apply(context: typer.Context) -> None:
    """Apply dotfiles, then sync skills once through the chezmoi hook."""
    delegate("apply", context.args, needs=("uv",))


@app.command(context_settings=PASSTHROUGH)
def update(
    context: typer.Context,
    no_apply: Annotated[
        bool,
        typer.Option(
            "--no-apply", help="Pull only; leave dotfiles and skills untouched."
        ),
    ] = False,
) -> None:
    """Pull Rig, then apply it and sync skills once through the chezmoi hook."""
    if no_apply:
        # Without apply, chezmoi runs no scripts, so the skill sync hook stays idle.
        # Last so a passed-through --apply cannot override it; chezmoi keeps the
        # last value of a repeated flag.
        delegate("update", [*context.args, "--apply=false"])
    else:
        delegate("update", context.args, needs=("uv",))


@app.command()
def init(
    repo: Annotated[
        str,
        typer.Argument(help="Configuration repository: OWNER/NAME or a Git URL."),
    ] = bootstrap.DEFAULT_REPO,
) -> None:
    """Set up this device's Rig checkout without applying it."""
    show_release_notice()
    try:
        try:
            executable = tools.find("init", "chezmoi")
        except tools.DependencyError:
            with errors.status(f"Installing chezmoi {bootstrap.CHEZMOI_VERSION}..."):
                installed = bootstrap.install_chezmoi()
            executable = str(installed)
            errors.print(f"Installed verified chezmoi to {installed}.")
            if shutil.which("chezmoi") is None:
                errors.print(
                    f"Rig finds it there; add {installed.parent} to PATH "
                    "to run chezmoi directly."
                )
        if bootstrap.is_configured(repo):
            typer.echo(f"Rig is already set up from {repo}.")
            raise typer.Exit()
        code = chezmoi.run("init", repo, executable=executable)
    except (
        tools.DependencyError,
        chezmoi.ChezmoiError,
        bootstrap.SetupError,
    ) as error:
        fail(error)
    if code == 0:
        typer.echo("Rig is set up. Run `rig diff` to preview, then `rig apply`.")
    raise typer.Exit(code)


def delegate_to_skills_engine(command: str, flags: list[str]) -> None:
    show_release_notice()
    try:
        code = skills_engine.run_engine(command, *flags)
    except (tools.DependencyError, chezmoi.ChezmoiError) as error:
        fail(error)
    raise typer.Exit(code)


@skills_app.command("sync")
def skills_sync(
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
    delegate_to_skills_engine("sync", flags)


@skills_app.command("update")
def skills_update(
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
    delegate_to_skills_engine("update", flags)


@self_app.command("update")
def self_update() -> None:
    """Upgrade rig to the latest stable release; the checkout and skills stay as-is."""
    try:
        outcome = release.update_cli(
            checking=lambda: errors.status("Checking for the latest rig release..."),
            on_upgrade=lambda current, latest: errors.print(
                f"Upgrading rig {current} to {latest}..."
            ),
        )
    except (release.ReleaseError, tools.DependencyError) as error:
        fail(error)
    match outcome:
        case release.UpToDate(current, latest):
            typer.echo(
                f"rig {current} is up to date (latest stable release: {latest})."
            )
        case release.Upgraded(current, latest):
            typer.echo(f"Upgraded rig {current} to {latest}.")
        case release.UpgradeInterrupted(code=code):
            raise typer.Exit(code)
