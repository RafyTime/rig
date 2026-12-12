"""Run the active checkout's skills engine, as the chezmoi after-hook does."""

import os

from rig import chezmoi, tools

SET_UP = "Set up Rig with `rig init` and try again."


def run_engine(command: str, *flags: str) -> int:
    """Run `skills.py <command>` from chezmoi's working tree against its destination."""
    name = f"skills {command}"
    # Check chezmoi before uv so a bare device reports chezmoi first, and uv before running chezmoi.
    tools.find(name, "chezmoi")
    uv = tools.find(name, "uv")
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
    return tools.exit_code(name, "uv", argv, env=environment)
