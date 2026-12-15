"""Shared CLI runner, git, and fake external-tool adapters for the test suite."""

import json
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).parents[1]

# Typer and Rich force color when these are set, as on GitHub Actions.
# Strip them so tests always check rig's plain redirected output.
COLOR_OVERRIDES = {"FORCE_COLOR", "PY_COLORS", "GITHUB_ACTIONS"}

# CI provisions both tools, so a missing one fails there instead of skipping.
needs_chezmoi = pytest.mark.skipif(
    not (os.environ.get("CI") or shutil.which("chezmoi")),
    reason="chezmoi required",
)
needs_chezmoi_and_uv = pytest.mark.skipif(
    not (os.environ.get("CI") or (shutil.which("chezmoi") and shutil.which("uv"))),
    reason="chezmoi and uv required",
)

RECORDING_SKILLS_ENGINE = """\
import json
import sys
from pathlib import Path

with Path(__file__).with_name("sync-calls.log").open("a") as log:
    print(json.dumps(sys.argv[1:]), file=log)
"""

# Stands in for `bunx skills@latest add <source> --skill <names...> ...`: copies
# each requested skill from the test's upstream folder and logs the request.
FAKE_BUNX = """\
import json
import shutil
import sys
from pathlib import Path

args = sys.argv[1:]
names = args[args.index("--skill") + 1 : args.index("--agent")]
upstream = Path(__file__).parent / "upstream"
with (Path(__file__).parent / "downloads.log").open("a") as log:
    print(json.dumps(names), file=log)
for name in names:
    shutil.copytree(upstream / name, Path.cwd() / ".agents/skills" / name)
"""


def rig(
    *args: str,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    input_text: str | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run the `rig` CLI as a subprocess with color overrides stripped."""
    environment = {
        key: value
        for key, value in (os.environ if env is None else env).items()
        if key not in COLOR_OVERRIDES
    }
    return subprocess.run(
        [sys.executable, "-m", "rig", *args],
        cwd=cwd,
        env=environment,
        input=input_text,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        check=False,
    )


def git(*args: str, cwd: Path) -> str:
    """Run git in `cwd` with a deterministic test identity."""
    result = subprocess.run(
        ["git", "-c", "user.name=Rig Test", "-c", "user.email=rig@example.invalid"]
        + list(args),
        cwd=cwd,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout.strip()


def _write_launcher(directory: Path, name: str, *, windows: str, posix: str) -> None:
    if os.name == "nt":
        # write_text already turns \n into CRLF on Windows.
        (directory / f"{name}.cmd").write_text(windows)
    else:
        path = directory / name
        path.write_text(posix)
        path.chmod(0o755)


def fake_tool(directory: Path, name: str, exit_code: int = 0) -> None:
    """Install a stand-in that echoes its arguments and exits with a known code."""
    _write_launcher(
        directory,
        name,
        windows=f"@echo {name} %*\n@exit /b {exit_code}\n",
        posix=f'#!/bin/sh\necho {name} "$@"\nexit {exit_code}\n',
    )


def fake_python_tool(directory: Path, name: str, source: str) -> None:
    """Install a Python-backed stand-in executable named `name` in `directory`."""
    script = directory / f"fake_{name}.py"
    script.write_text(source)
    _write_launcher(
        directory,
        name,
        windows=f'@"{sys.executable}" "{script}" %*\n',
        posix=(
            "#!/bin/sh\n"
            f'exec {shlex.quote(sys.executable)} {shlex.quote(str(script))} "$@"\n'
        ),
    )


def fake_bunx(directory: Path) -> None:
    """Install a stand-in `bunx` that copies skills from `directory/upstream`."""
    fake_python_tool(directory, "bunx", FAKE_BUNX)


def write_upstream_skill(tools: Path, name: str, content: str) -> None:
    """Write `SKILL.md` for a skill served by `fake_bunx(tools)`."""
    skill = tools / "upstream" / name
    skill.mkdir(parents=True, exist_ok=True)
    (skill / "SKILL.md").write_text(content)


def read_downloads(tools: Path) -> list[list[str]]:
    """Return the skill batches requested from `fake_bunx(tools)`."""
    log = tools / "downloads.log"
    if not log.exists():
        return []
    return [json.loads(line) for line in log.read_text().splitlines()]


def publish_release(latest: Path, tag: str) -> None:
    """Serve `tag` as the latest stable release, shaped like GitHub's API."""
    latest.write_text(json.dumps({"tag_name": tag}))


def development_build(tmp_path: Path, env: dict[str, str]) -> dict[str, str]:
    """`env` with rig reporting a version that is not a stable release."""
    # Python finds PYTHONPATH's metadata before the installed rig's.
    metadata = tmp_path / "dev" / "rig-0.3.0.dev1.dist-info"
    metadata.mkdir(parents=True)
    (metadata / "METADATA").write_text("Name: rig\nVersion: 0.3.0.dev1\n")
    return dict(env, PYTHONPATH=str(metadata.parent))
