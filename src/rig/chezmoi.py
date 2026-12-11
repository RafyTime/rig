"""Delegate dotfile operations to the active chezmoi setup."""

import json
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

type Tool = Literal["chezmoi", "uv"]

PURPOSE: dict[Tool, tuple[str, str]] = {
    "chezmoi": ("to manage dotfiles", "https://www.chezmoi.io/install/"),
    "uv": (
        "to run the skills engine",
        "https://docs.astral.sh/uv/getting-started/installation/",
    ),
}


DOCTOR = "Check that `chezmoi doctor` passes, then try again."


class DependencyError(Exception):
    """A tool rig delegates to is missing or cannot be started."""


class ChezmoiError(Exception):
    """Chezmoi failed or returned an unreadable configuration."""


@dataclass(frozen=True)
class Checkout:
    """Paths of the active chezmoi checkout."""

    working_tree: Path
    dest_dir: Path


def local_bin() -> Path:
    """Where `rig init` installs chezmoi, which may not be on PATH."""
    return Path.home() / ".local" / "bin"


def find(command: str, tool: Tool) -> str:
    executable = shutil.which(tool)
    if executable is None and tool == "chezmoi":
        executable = shutil.which(tool, path=str(local_bin()))
    if executable is None:
        purpose, install = PURPOSE[tool]
        # rig init installs chezmoi itself, so it is the next step everywhere else.
        step = (
            f"Run rig init to install it, or install it from {install}."
            if tool == "chezmoi" and command != "init"
            else f"Install it from {install} and try again."
        )
        raise DependencyError(
            f"rig {command} needs {tool} {purpose}, but it is not on PATH. {step}"
        )
    return executable


def launch(
    command: str,
    tool: Tool,
    argv: list[str],
    *,
    capture: bool = False,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[bytes]:
    """Run a tool `find` located, reporting a failed start as a DependencyError."""
    try:
        return subprocess.run(argv, capture_output=capture, env=env, check=False)
    except OSError as error:
        raise DependencyError(
            f"rig {command} could not start {tool} at {argv[0]}: {error}. "
            f"Reinstall it from {PURPOSE[tool][1]} and try again."
        ) from error


def exit_code(
    command: str, tool: Tool, argv: list[str], *, env: dict[str, str] | None = None
) -> int:
    """Run a tool with inherited stdio and return its exit code as a shell would."""
    try:
        code = launch(command, tool, argv, env=env).returncode
    except KeyboardInterrupt:
        return 130  # Shell convention for an interrupted command.
    # POSIX reports a signal death as -signum; shells report 128 + signum.
    return 128 - code if code < 0 else code


def output(command: str, *args: str, recovery: str = DOCTOR) -> str:
    """Capture stdout from `chezmoi <args>`, raising ChezmoiError on failure."""
    executable = find(command, "chezmoi")
    result = launch(command, "chezmoi", [executable, *args], capture=True)
    if result.returncode != 0:
        reason = (
            result.stderr.decode("utf-8", errors="replace").strip()
            or f"exit status {result.returncode}"
        )
        raise ChezmoiError(f"`chezmoi {' '.join(args)}` failed ({reason}). {recovery}")
    try:
        return result.stdout.decode("utf-8")
    except UnicodeDecodeError as error:
        raise ChezmoiError(
            f"rig {command} could not decode output from `chezmoi {' '.join(args)}` "
            f"({error}). {recovery}"
        ) from error


def inspect(command: str) -> Checkout:
    """Read the active checkout's working tree and destination from chezmoi."""
    raw = output(command, "dump-config", "--format", "json")
    try:
        config = json.loads(raw)
        working_tree = config["workingTree"]
        dest_dir = config["destDir"]
        if not isinstance(working_tree, str) or not isinstance(dest_dir, str):
            raise TypeError("workingTree and destDir must be strings")
        if not working_tree or not dest_dir:
            raise ValueError("workingTree and destDir must be non-empty")
    except (json.JSONDecodeError, KeyError, TypeError, ValueError) as error:
        raise ChezmoiError(
            f"rig {command} could not read chezmoi's configuration ({error!r}). {DOCTOR}"
        ) from error
    return Checkout(working_tree=Path(working_tree), dest_dir=Path(dest_dir))


def run(command: str, *args: str, needs: tuple[Tool, ...] = ()) -> int:
    """Run `chezmoi <command>` with inherited stdio.

    Chezmoi resolves its own configured source and destination, so this works from
    any directory, and its output, prompts, and exit code reach the caller unchanged.
    """
    executable = find(command, "chezmoi")
    for tool in needs:
        find(command, tool)
    return exit_code(command, "chezmoi", [executable, command, *args])
