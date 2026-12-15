"""Locate and run external CLI tools that rig delegates to."""

import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

type Tool = Literal["chezmoi", "uv", "bunx"]

INSTALL_URL: dict[Tool, str] = {
    "chezmoi": "https://www.chezmoi.io/install/",
    "uv": "https://docs.astral.sh/uv/getting-started/installation/",
    "bunx": "https://bun.sh/docs/installation",
}

DEFAULT_PURPOSE: dict[Tool, str] = {
    "chezmoi": "to manage dotfiles",
    "uv": "to run the skills engine",
    "bunx": "to download skills",
}


class DependencyError(Exception):
    """A tool rig delegates to is missing or cannot be started."""


@dataclass(frozen=True)
class Result:
    """Outcome of running an external tool with inherited stdio."""

    code: int
    interrupted: bool = False


def local_bin() -> Path:
    """Where `rig init` installs chezmoi, which may not be on PATH."""
    return Path.home() / ".local" / "bin"


def _caller(command: str | None) -> str:
    return f"rig {command}" if command else "rig"


def find(command: str | None, tool: Tool, *, purpose: str | None = None) -> str:
    """Locate `tool` on PATH (or `~/.local/bin` for chezmoi), or raise DependencyError."""
    executable = shutil.which(tool)
    if executable is None and tool == "chezmoi":
        executable = shutil.which(tool, path=str(local_bin()))
    if executable is None:
        install = INSTALL_URL[tool]
        reason = DEFAULT_PURPOSE[tool] if purpose is None else purpose
        # rig init installs chezmoi itself, so it is the next step everywhere else.
        step = (
            f"Run rig init to install it, or install it from {install}."
            if tool == "chezmoi" and command != "init"
            else f"Install it from {install} and try again."
        )
        raise DependencyError(
            f"{_caller(command)} needs {tool} {reason}, but it is not on PATH. {step}"
        )
    return executable


def launch(
    command: str | None,
    tool: Tool,
    argv: list[str],
    *,
    capture: bool = False,
    merge_stderr: bool = False,
    env: dict[str, str] | None = None,
    cwd: Path | None = None,
    timeout: float | None = None,
) -> subprocess.CompletedProcess[bytes]:
    """Run a tool `find` located, reporting a failed start as a DependencyError."""
    if merge_stderr and not capture:
        raise ValueError("merge_stderr requires capture=True")
    stdout = subprocess.PIPE if capture else None
    stderr = subprocess.STDOUT if merge_stderr else subprocess.PIPE if capture else None
    try:
        return subprocess.run(
            argv,
            stdout=stdout,
            stderr=stderr,
            env=env,
            cwd=cwd,
            timeout=timeout,
            check=False,
        )
    except OSError as error:
        raise DependencyError(
            f"{_caller(command)} could not start {tool} at {argv[0]}: {error}. "
            f"Reinstall it from {INSTALL_URL[tool]} and try again."
        ) from error


def run(
    command: str | None,
    tool: Tool,
    argv: list[str],
    *,
    env: dict[str, str] | None = None,
) -> Result:
    """Run a tool with inherited stdio, translating KeyboardInterrupt and POSIX signals."""
    try:
        code = launch(command, tool, argv, env=env).returncode
    except KeyboardInterrupt:
        return Result(
            130, interrupted=True
        )  # Shell convention for an interrupted command.
    if code < 0:
        # POSIX reports a signal death as -signum; shells report 128 + signum.
        return Result(128 - code, interrupted=True)
    return Result(code)


def exit_code(
    command: str | None,
    tool: Tool,
    argv: list[str],
    *,
    env: dict[str, str] | None = None,
) -> int:
    """Run a tool with inherited stdio and return its exit code as a shell would."""
    return run(command, tool, argv, env=env).code
