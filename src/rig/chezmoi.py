"""Delegate dotfile operations to the active chezmoi setup."""

import json
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from rig import tools

DOCTOR = "Check that `chezmoi doctor` passes, then try again."


class ChezmoiError(Exception):
    """Chezmoi failed or returned an unreadable configuration."""


@dataclass(frozen=True)
class Checkout:
    """Paths of the active chezmoi checkout."""

    working_tree: Path
    dest_dir: Path


def output(command: str, *args: str, recovery: str = DOCTOR) -> str:
    """Capture stdout from `chezmoi <args>`, raising ChezmoiError on failure."""
    executable = tools.find(command, "chezmoi")
    result = tools.launch(command, "chezmoi", [executable, *args], capture=True)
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


def inspect(command: str, *, config_args: Sequence[str] = ()) -> Checkout:
    """Read the active checkout's working tree and destination from chezmoi."""
    raw = output(command, "dump-config", "--format", "json", *config_args)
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


def run(command: str, *args: str, executable: str | None = None) -> int:
    """Run `chezmoi <command>` with inherited stdio.

    Chezmoi resolves its own configured source and destination, so this works from
    any directory, and its output, prompts, and exit code reach the caller unchanged.
    """
    binary = tools.find(command, "chezmoi") if executable is None else executable
    return tools.exit_code(command, "chezmoi", [binary, command, *args])
