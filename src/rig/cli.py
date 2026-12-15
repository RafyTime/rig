"""Command parsing and dispatch for the rig CLI."""

import shutil
from collections.abc import Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass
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
# Chezmoi flags that consume a required value (either the rest of a short-flag
# cluster or the next argv token). `-R` / `--refresh-externals` uses an optional
# value (`=always`) so it never consumes following characters or tokens.
_CHEZMOI_VALUE_SHORT_FLAGS = frozenset("cDioSWx")
_CHEZMOI_CHECKOUT_SHORT_FLAGS = frozenset("cDSW")
_CHEZMOI_CHECKOUT_LONG_FLAGS = frozenset(
    {
        "--config",
        "--config-format",
        "--destination",
        "--source",
        "--working-tree",
    }
)
_CHEZMOI_VALUE_LONG_FLAGS = _CHEZMOI_CHECKOUT_LONG_FLAGS | frozenset(
    {
        "--age-recipient",
        "--age-recipient-file",
        "--cache",
        "--color",
        "--exclude",
        "--include",
        "--mode",
        "--output",
        "--override-data",
        "--override-data-file",
        "--persistent-state",
        "--progress",
        "--use-builtin-age",
        "--use-builtin-git",
    }
)


@dataclass(frozen=True)
class _ParsedChezmoiArgs:
    dry_run: bool
    apply: bool
    terminator_index: int
    checkout_args: tuple[str, ...]


def _parse_bool_value(raw: str, current: bool) -> bool:
    lowered = raw.lower()
    if lowered in _TRUE_VALUES:
        return True
    if lowered in _FALSE_VALUES:
        return False
    return current


def _parse_chezmoi_args(args: Sequence[str]) -> _ParsedChezmoiArgs:
    """Scan passthrough chezmoi args with pflag semantics.

    Tracks last-wins ``--dry-run``/``-n`` and ``--apply``/``-a`` values, the
    true ``--`` option terminator, and any checkout/destination overrides
    (``--config``, ``--config-format``, ``--destination``, ``--source``,
    ``--working-tree``) so ``chezmoi.inspect`` targets the same checkout/home.
    """
    dry_run = False
    apply_flag = True
    checkout_args: list[str] = []
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "--":
            return _ParsedChezmoiArgs(
                dry_run=dry_run,
                apply=apply_flag,
                terminator_index=i,
                checkout_args=tuple(checkout_args),
            )
        if arg == "--dry-run":
            dry_run = True
        elif arg.startswith("--dry-run="):
            dry_run = _parse_bool_value(arg.split("=", 1)[1], dry_run)
        elif arg == "--apply":
            apply_flag = True
        elif arg.startswith("--apply="):
            apply_flag = _parse_bool_value(arg.split("=", 1)[1], apply_flag)
        elif arg.startswith("--"):
            flag_name, eq, _ = arg.partition("=")
            if eq:
                if flag_name in _CHEZMOI_CHECKOUT_LONG_FLAGS:
                    checkout_args.append(arg)
            elif flag_name in _CHEZMOI_VALUE_LONG_FLAGS and i + 1 < len(args):
                if flag_name in _CHEZMOI_CHECKOUT_LONG_FLAGS:
                    checkout_args.extend((flag_name, args[i + 1]))
                i += 1
        elif arg.startswith("-") and len(arg) > 1:
            cluster, eq, raw = arg[1:].partition("=")
            for index, ch in enumerate(cluster):
                if ch in _CHEZMOI_VALUE_SHORT_FLAGS:
                    is_checkout = ch in _CHEZMOI_CHECKOUT_SHORT_FLAGS
                    if index < len(cluster) - 1:
                        if is_checkout:
                            val = cluster[index + 1 :] + (eq + raw if eq else "")
                            checkout_args.extend((f"-{ch}", val))
                    elif eq:
                        if is_checkout:
                            checkout_args.append(f"-{ch}={raw}")
                    elif i + 1 < len(args):
                        if is_checkout:
                            checkout_args.extend((f"-{ch}", args[i + 1]))
                        i += 1
                    break
                if ch == "n":
                    if eq and index == len(cluster) - 1:
                        dry_run = _parse_bool_value(raw, dry_run)
                    else:
                        dry_run = True
                elif ch == "a":
                    if eq and index == len(cluster) - 1:
                        apply_flag = _parse_bool_value(raw, apply_flag)
                    else:
                        apply_flag = True
        i += 1
    return _ParsedChezmoiArgs(
        dry_run=dry_run,
        apply=apply_flag,
        terminator_index=len(args),
        checkout_args=tuple(checkout_args),
    )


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
    config_args: Sequence[str] = (),
) -> int:
    try:
        checkout = chezmoi.inspect(caller, config_args=config_args)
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
    parsed = _parse_chezmoi_args(context.args)
    code = _run_chezmoi("diff", context.args)
    if code != 0:
        raise typer.Exit(code)
    raise typer.Exit(
        _execute_skills("diff", "sync", dry_run=True, config_args=parsed.checkout_args)
    )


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
    parsed = _parse_chezmoi_args(context.args)
    if dry_run:
        # Last among options so a passed-through --dry-run=false cannot override
        # it, while staying before any true '--' terminator (not a flag value).
        args.insert(parsed.terminator_index, "--dry-run")
    effective_dry_run = dry_run or parsed.dry_run
    code = _run_chezmoi("apply", args)
    if code != 0:
        raise typer.Exit(code)
    raise typer.Exit(
        _execute_skills(
            "apply",
            "sync",
            dry_run=effective_dry_run,
            config_args=parsed.checkout_args,
        )
    )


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
    parsed = _parse_chezmoi_args(context.args)
    if no_apply:
        # Last among options so a passed-through --apply cannot override it,
        # while staying before any true '--' terminator.
        args.insert(parsed.terminator_index, "--apply=false")
    if dry_run:
        # Last among options so a passed-through --dry-run=false cannot override
        # it, while staying before any true '--' terminator.
        args.insert(parsed.terminator_index, "--dry-run")
    effective_dry_run = dry_run or parsed.dry_run
    effective_apply = not no_apply and parsed.apply
    code = _run_chezmoi("update", args)
    if code != 0 or not effective_apply:
        raise typer.Exit(code)
    raise typer.Exit(
        _execute_skills(
            "update",
            "sync",
            dry_run=effective_dry_run,
            config_args=parsed.checkout_args,
        )
    )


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
