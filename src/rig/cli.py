"""Command parsing and dispatch for the rig CLI."""

import shutil
from collections.abc import Sequence
from contextlib import AbstractContextManager
from importlib.metadata import version
from typing import Annotated

import typer

from rig import bootstrap, chezmoi, release, tools
from rig import skills as skills_engine
from rig.report import errors, fail, render_skills_report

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


_TRUE_VALUES = frozenset({"1", "t", "true"})
_FALSE_VALUES = frozenset({"0", "f", "false"})
# Chezmoi short flags that consume the remainder of a short-flag cluster as a value.
_CHEZMOI_VALUE_SHORT_FLAGS = frozenset("cDioRSWx")


def _parse_bool_flag(
    args: Sequence[str],
    *,
    long_name: str,
    short_name: str,
    default: bool,
) -> bool:
    """Return the effective last-wins value of a chezmoi boolean flag in args."""
    value = default
    long_prefix = f"{long_name}="
    short_char = short_name.lstrip("-")
    for arg in args:
        if arg == "--":
            break
        if arg == long_name:
            value = True
        elif arg.startswith(long_prefix):
            raw = arg.split("=", 1)[1].lower()
            if raw in _TRUE_VALUES:
                value = True
            elif raw in _FALSE_VALUES:
                value = False
        elif arg.startswith("-") and not arg.startswith("--") and len(arg) > 1:
            cluster, eq, raw = arg[1:].partition("=")
            for index, ch in enumerate(cluster):
                if ch in _CHEZMOI_VALUE_SHORT_FLAGS:
                    break
                if ch == short_char:
                    if eq and index == len(cluster) - 1:
                        lowered = raw.lower()
                        if lowered in _TRUE_VALUES:
                            value = True
                        elif lowered in _FALSE_VALUES:
                            value = False
                    else:
                        value = True
    return value


def _insert_flag(args: list[str], flag: str) -> None:
    """Insert flag last among options (before any '--' terminator)."""
    try:
        index = args.index("--")
    except ValueError:
        args.append(flag)
    else:
        args.insert(index, flag)


def _run_chezmoi(command: str, args: Sequence[str]) -> int:
    try:
        executable = tools.find(command, "chezmoi")
        return chezmoi.run(command, *args, executable=executable)
    except tools.DependencyError as error:
        fail(error)


def _execute_skills(
    caller: str,
    action: skills_engine.Command,
    *,
    dry_run: bool = False,
    adopt_existing: bool = False,
    only: list[str] | None = None,
) -> int:
    try:
        checkout = chezmoi.inspect(caller)
        if action == "sync":
            report = skills_engine.sync(
                checkout.working_tree,
                checkout.dest_dir,
                dry_run=dry_run,
                adopt_existing=adopt_existing,
                confirm=confirm_skill_removals,
                on_download=download_status,
            )
        else:
            report = skills_engine.update(
                checkout.working_tree,
                checkout.dest_dir,
                only=only,
                dry_run=dry_run,
                confirm=confirm_skill_removals,
                on_download=download_status,
            )
    except (
        tools.DependencyError,
        chezmoi.ChezmoiError,
        skills_engine.SkillsError,
    ) as error:
        fail(error)
    render_skills_report(report)
    return report.exit_code


# Extra arguments pass through to chezmoi, e.g. `rig diff --exclude scripts`.
PASSTHROUGH = {"allow_extra_args": True, "ignore_unknown_options": True}


@app.command(context_settings=PASSTHROUGH)
def diff(context: typer.Context) -> None:
    """Preview pending dotfile and skill changes without writing anything."""
    show_release_notice()
    code = _run_chezmoi("diff", context.args)
    if code != 0:
        raise typer.Exit(code)
    raise typer.Exit(_execute_skills("diff", "sync", dry_run=True))


@app.command(context_settings=PASSTHROUGH)
def apply(
    context: typer.Context,
    dry_run: Annotated[
        bool,
        typer.Option(
            "-n",
            "--dry-run",
            help="Preview dotfile and skill changes without writing anything.",
        ),
    ] = False,
) -> None:
    """Apply dotfiles, then sync skills once."""
    show_release_notice()
    args = list(context.args)
    if dry_run:
        # Last among options so a passed-through --dry-run=false cannot override
        # it, while staying before any '--' terminator.
        _insert_flag(args, "--dry-run")
    effective_dry_run = dry_run or _parse_bool_flag(
        context.args, long_name="--dry-run", short_name="-n", default=False
    )
    code = _run_chezmoi("apply", args)
    if code != 0:
        raise typer.Exit(code)
    raise typer.Exit(_execute_skills("apply", "sync", dry_run=effective_dry_run))


@app.command(context_settings=PASSTHROUGH)
def update(
    context: typer.Context,
    no_apply: Annotated[
        bool,
        typer.Option(
            "--no-apply", help="Pull only; leave dotfiles and skills untouched."
        ),
    ] = False,
    dry_run: Annotated[
        bool,
        typer.Option(
            "-n",
            "--dry-run",
            help="Preview dotfile and skill changes without modifying dotfiles or installed copies.",
        ),
    ] = False,
) -> None:
    """Pull Rig, then apply dotfiles and sync skills once."""
    show_release_notice()
    args = list(context.args)
    if dry_run:
        # Last among options so a passed-through --dry-run=false cannot override
        # it, while staying before any '--' terminator.
        _insert_flag(args, "--dry-run")
    if no_apply:
        # Last among options so a passed-through --apply cannot override it,
        # while staying before any '--' terminator.
        _insert_flag(args, "--apply=false")
    effective_dry_run = dry_run or _parse_bool_flag(
        context.args, long_name="--dry-run", short_name="-n", default=False
    )
    effective_apply = not no_apply and _parse_bool_flag(
        context.args, long_name="--apply", short_name="-a", default=True
    )
    code = _run_chezmoi("update", args)
    if code != 0 or not effective_apply:
        raise typer.Exit(code)
    raise typer.Exit(_execute_skills("update", "sync", dry_run=effective_dry_run))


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


def confirm_skill_removals(removals: Sequence[skills_engine.PendingRemoval]) -> bool:
    if not release.interactive():
        return False
    by_skill: dict[str, list[str]] = {}
    for item in removals:
        by_skill.setdefault(item.skill, []).append(item.destination)
    summary = ", ".join(
        f"{name} ({', '.join(dests)})" for name, dests in sorted(by_skill.items())
    )
    errors.print(f"Pending removal: {summary}")
    try:
        return typer.confirm("Remove these managed skills?", default=False, err=True)
    except typer.Abort:
        return False


def download_status(
    source: str, names: Sequence[str]
) -> AbstractContextManager[object]:
    label = names[0] if len(names) == 1 else f"{len(names)} skills"
    return errors.status(f"Downloading {label} from {source}...")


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
    show_release_notice()
    raise typer.Exit(
        _execute_skills(
            "skills sync", "sync", dry_run=dry_run, adopt_existing=adopt_existing
        )
    )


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
    show_release_notice()
    raise typer.Exit(
        _execute_skills("skills update", "update", dry_run=dry_run, only=skills or None)
    )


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
