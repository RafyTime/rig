"""Upgrade the installed CLI through `rig self update`."""

import os
import shutil
import subprocess
import sys
import time
import tomllib
from importlib.metadata import version
from pathlib import Path

import pytest
from helpers import (
    REPO,
    development_build,
    fake_tool,
    git,
    publish_release,
    rig,
)

from rig import release as rig_release
from rig import tools


@pytest.fixture
def device(tmp_path: Path, latest: Path):
    """Fake uv and chezmoi on PATH, with the latest release served from a file."""
    tools = tmp_path / "bin"
    tools.mkdir()
    fake_tool(tools, "uv")
    fake_tool(tools, "chezmoi")
    return dict(
        os.environ,
        PATH=str(tools),
        RIG_RELEASES_URL=latest.as_uri(),
    )


def test_release_env_hooks_are_read_at_call_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    first = tmp_path / "first.json"
    second = tmp_path / "second.json"
    publish_release(first, "v1.2.3")
    publish_release(second, "v4.5.6")

    monkeypatch.setenv("RIG_RELEASES_URL", first.as_uri())
    monkeypatch.setenv("RIG_RELEASE_SOURCE", "https://example.invalid/rig-one")
    release_one = rig_release.latest_stable()
    assert release_one == rig_release.Release("v1.2.3", rig_release.Version(1, 2, 3))
    assert rig_release.install_command(release_one) == [
        "uv",
        "tool",
        "install",
        "--force",
        "git+https://example.invalid/rig-one@v1.2.3",
    ]

    monkeypatch.setenv("RIG_RELEASES_URL", second.as_uri())
    monkeypatch.setenv("RIG_RELEASE_SOURCE", "https://example.invalid/rig-two")
    release_two = rig_release.latest_stable()
    assert release_two == rig_release.Release("v4.5.6", rig_release.Version(4, 5, 6))
    assert rig_release.install_command(release_two) == [
        "uv",
        "tool",
        "install",
        "--force",
        "git+https://example.invalid/rig-two@v4.5.6",
    ]

    bad = tmp_path / "bad.json"
    bad.write_text("{}")
    monkeypatch.setenv("RIG_RELEASES_URL", bad.as_uri())
    with pytest.raises(rig_release.ReleaseError) as error:
        rig_release.latest_stable()
    assert bad.as_uri() in str(error.value)
    assert "https://example.invalid/rig-two" in str(error.value)


def test_newer_release_is_installed_by_uv_without_touching_the_checkout(
    device: dict[str, str], latest: Path
):
    publish_release(latest, "v99.0.0")

    result = rig("self", "update", env=device)

    assert result.returncode == 0, result.stderr
    assert f"Upgrading rig {version('rig')} to 99.0.0..." in result.stderr
    # Only uv runs; chezmoi, and so the checkout and skills, stay untouched.
    installer, outcome = result.stdout.strip().splitlines()
    assert installer == (
        "uv tool install --force git+https://github.com/RafyTime/rig@v99.0.0"
    )
    assert outcome == f"Upgraded rig {version('rig')} to 99.0.0."


@pytest.mark.parametrize("tag", [f"v{version('rig')}", "v0.0.1"])
def test_current_cli_reports_up_to_date_without_installing(
    device: dict[str, str], latest: Path, tag: str
):
    publish_release(latest, tag)

    result = rig("self", "update", env=device)

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == (
        f"rig {version('rig')} is up to date (latest stable release: {tag[1:]})."
    )


def assert_fails_with(result, *hints: str) -> None:
    assert result.returncode == 1
    assert "Traceback" not in result.stderr
    assert "\x1b[" not in result.stderr
    for hint in hints:
        assert hint in result.stderr


def test_unreachable_release_service_stops_with_recovery_step(device: dict[str, str]):
    # Nothing is published, so the release service cannot answer.
    result = rig("self", "update", env=device)

    assert_fails_with(
        result, "rig could not reach the release service", "Check your connection"
    )
    assert result.stdout == ""


@pytest.mark.parametrize("response", ["{}", '{"tag_name": "v1.0.0-rc.1"}', "<html>"])
def test_unreadable_latest_release_stops_with_manual_install_step(
    device: dict[str, str], latest: Path, response: str
):
    latest.write_text(response)

    result = rig("self", "update", env=device)

    assert_fails_with(
        result,
        "rig could not read the latest release",
        "uv tool install git+https://github.com/RafyTime/rig@<tag>",
    )
    assert result.stdout == ""


def test_development_build_stops_with_install_step(
    tmp_path: Path, device: dict[str, str], latest: Path
):
    publish_release(latest, "v99.0.0")

    result = rig("self", "update", env=development_build(tmp_path, device))

    assert_fails_with(
        result,
        "rig cannot tell which stable release is installed",
        "uv tool install --force git+https://github.com/RafyTime/rig@<tag>",
    )
    assert result.stdout == ""


def test_missing_uv_stops_with_install_step(
    tmp_path: Path, device: dict[str, str], latest: Path
):
    publish_release(latest, "v99.0.0")
    no_uv = tmp_path / "no-uv"
    no_uv.mkdir()

    result = rig("self", "update", env=dict(device, PATH=str(no_uv)))

    assert_fails_with(
        result, "rig needs uv to install rig 99.0.0", "https://docs.astral.sh/uv/"
    )


def test_uv_that_cannot_start_stops_with_install_step(
    tmp_path: Path, device: dict[str, str], latest: Path
):
    publish_release(latest, "v99.0.0")
    broken_dir = tmp_path / "broken-uv"
    broken_dir.mkdir()
    broken = broken_dir / ("uv.exe" if os.name == "nt" else "uv")
    broken.write_bytes(b"not an executable")
    broken.chmod(0o755)

    result = rig("self", "update", env=dict(device, PATH=str(broken_dir)))

    assert_fails_with(
        result,
        "rig could not start uv",
        "https://docs.astral.sh/uv/getting-started/installation/",
    )
    assert "Upgraded" not in result.stdout


@pytest.mark.skipif(os.name == "nt", reason="POSIX signals")
def test_uv_killed_by_signal_reports_shell_status(
    tmp_path: Path, device: dict[str, str], latest: Path
):
    publish_release(latest, "v99.0.0")
    signal_dir = tmp_path / "signal-uv"
    signal_dir.mkdir()
    uv = signal_dir / "uv"
    uv.write_text("#!/bin/sh\nkill -TERM $$\n")
    uv.chmod(0o755)

    result = rig("self", "update", env=dict(device, PATH=f"{signal_dir}:/bin:/usr/bin"))

    assert result.returncode == 128 + 15
    assert "Upgraded" not in result.stdout
    assert "Traceback" not in result.stderr


@pytest.mark.parametrize("failure", [KeyboardInterrupt(), OSError("cannot start")])
def test_windows_recovery_restores_moved_files_on_interrupt_or_start_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    failure: BaseException,
):
    launcher = tmp_path / "rig.exe"
    launcher.write_bytes(b"original launcher")
    monkeypatch.setattr(rig_release.sys, "platform", "win32")
    monkeypatch.setattr(rig_release, "running_files", lambda: [launcher])
    monkeypatch.setattr(rig_release, "installed", lambda: rig_release.Version(0, 3, 0))
    monkeypatch.setattr(
        rig_release,
        "latest_stable",
        lambda: rig_release.Release("v99.0.0", rig_release.Version(99, 0, 0)),
    )
    monkeypatch.setattr(tools, "find", lambda *_args, **_kwargs: "uv")

    def fail_run(*_args, **_kwargs):
        assert not launcher.exists()  # Moved aside before uv starts.
        raise failure

    monkeypatch.setattr(tools.subprocess, "run", fail_run)

    if isinstance(failure, KeyboardInterrupt):
        assert rig_release.update_cli() == rig_release.UpgradeInterrupted(
            current=rig_release.Version(0, 3, 0),
            latest=rig_release.Version(99, 0, 0),
            code=130,
        )
    else:
        with pytest.raises(tools.DependencyError, match="could not start uv"):
            rig_release.update_cli()

    assert "Upgraded" not in capsys.readouterr().out
    assert launcher.read_bytes() == b"original launcher"


def stale_temp_layout(tmp_path: Path) -> tuple[Path, Path, Path, Path, Path]:
    """Create a temp dir with stale, locked, fresh, and unrelated self-update dirs."""
    temp_root = tmp_path / "temp"
    stale = temp_root / "rig-self-update-stale"
    locked = temp_root / "rig-self-update-locked"
    fresh = temp_root / "rig-self-update-fresh"
    unrelated = temp_root / "other-dir"
    for directory in (stale, locked, fresh, unrelated):
        directory.mkdir(parents=True)
    (stale / "0-rig.exe").write_bytes(b"old launcher")
    (locked / "0-rig.exe").write_bytes(b"in-use launcher")
    (unrelated / "keep.txt").write_text("keep")
    old = time.time() - rig_release.STALE_TEMP_AGE - 10
    for directory in (stale, locked):
        os.utime(directory, (old, old))
    return temp_root, stale, locked, fresh, unrelated


@pytest.mark.skipif(sys.platform != "win32", reason="Windows self-update temp cleanup")
def test_windows_self_update_prunes_stale_temp_dirs_and_ignores_locked_ones(
    tmp_path: Path, device: dict[str, str], latest: Path
):
    publish_release(latest, "v99.0.0")
    temp_root, stale, locked, fresh, unrelated = stale_temp_layout(tmp_path)

    with (locked / "0-rig.exe").open("rb"):
        result = rig(
            "self",
            "update",
            env=dict(device, TEMP=str(temp_root), TMP=str(temp_root)),
        )

    assert result.returncode == 0, result.stderr
    assert not stale.exists()
    assert locked.exists()
    assert fresh.exists()
    assert (unrelated / "keep.txt").read_text() == "keep"


def test_windows_stale_temp_cleanup_tolerates_locked_dir_and_preserves_other_entries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    temp_root, stale, locked, fresh, unrelated = stale_temp_layout(tmp_path)
    plain_file = temp_root / "rig-self-update-note.txt"
    plain_file.write_text("not a directory")

    real_rmtree = shutil.rmtree

    def flaky_rmtree(path: Path, *, ignore_errors: bool = False) -> None:
        if Path(path) == locked:
            if ignore_errors:
                return
            raise PermissionError("file in use")
        real_rmtree(path, ignore_errors=ignore_errors)

    monkeypatch.setattr(rig_release.sys, "platform", "win32")
    monkeypatch.setattr(rig_release, "running_files", list)
    monkeypatch.setattr(rig_release.tempfile, "gettempdir", lambda: str(temp_root))
    monkeypatch.setattr(rig_release.shutil, "rmtree", flaky_rmtree)
    monkeypatch.setattr(tools, "find", lambda *_args, **_kwargs: "uv")
    monkeypatch.setattr(tools, "run", lambda *_args, **_kwargs: tools.Result(0))

    assert (
        rig_release.upgrade(
            rig_release.Release("v99.0.0", rig_release.Version(99, 0, 0))
        )
        == 0
    )
    assert not stale.exists()
    assert locked.exists()
    assert fresh.exists()
    assert unrelated.exists()
    assert plain_file.exists()


def test_failed_install_keeps_uv_output_and_names_the_manual_command(
    device: dict[str, str], latest: Path
):
    publish_release(latest, "v99.0.0")
    fake_tool(Path(device["PATH"]), "uv", exit_code=2)

    result = rig("self", "update", env=device)

    assert_fails_with(
        result,
        "uv could not install rig 99.0.0 (exit status 2)",
        "uv tool install --force git+https://github.com/RafyTime/rig@v99.0.0",
    )
    assert result.stdout.startswith("uv tool install")
    assert "Upgraded" not in result.stdout


@pytest.mark.skipif(
    not (os.environ.get("CI") or (shutil.which("git") and shutil.which("uv"))),
    reason="git and uv required",
)
def test_installed_tagged_build_upgrades_itself_to_a_newer_tag(tmp_path: Path):
    """A real uv tool install of one tag replaces itself with the next tag's build."""
    old = tomllib.loads((REPO / "pyproject.toml").read_text())["project"]["version"]
    major, minor, patch = old.split(".")
    new = f"{major}.{minor}.{int(patch) + 1}"
    source, bin_dir = tmp_path / "source", tmp_path / "bin"
    latest = tmp_path / "latest.json"
    environment = dict(
        os.environ,
        UV_TOOL_DIR=str(tmp_path / "tools"),
        UV_TOOL_BIN_DIR=str(bin_dir),
        RIG_RELEASES_URL=latest.as_uri(),
        RIG_RELEASE_SOURCE=source.as_uri(),
    )

    def run(*command: str, cwd: Path = source):
        result = subprocess.run(
            command,
            cwd=cwd,
            env=environment,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=300,
            check=False,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        return result

    shutil.copytree(
        REPO / "src", source / "src", ignore=shutil.ignore_patterns("__pycache__")
    )
    shutil.copy2(REPO / "pyproject.toml", source)
    git("init", "--quiet", cwd=source)
    for release in (old, new):
        pyproject = source / "pyproject.toml"
        pyproject.write_text(
            pyproject.read_text().replace(
                f'version = "{old}"', f'version = "{release}"'
            )
        )
        git("add", ".", cwd=source)
        git("commit", "--quiet", "--allow-empty", "--message", release, cwd=source)
        git("tag", f"v{release}", cwd=source)
    run("uv", "tool", "install", f"git+{source.as_uri()}@v{old}", cwd=tmp_path)
    installed = shutil.which("rig", path=str(bin_dir))
    assert installed
    publish_release(latest, f"v{new}")

    upgraded = run(installed, "self", "update", cwd=tmp_path)

    assert f"Upgraded rig {old} to {new}." in upgraded.stdout
    assert run(installed, "--version", cwd=tmp_path).stdout.strip() == f"rig {new}"
    current = run(installed, "self", "update", cwd=tmp_path)
    assert f"rig {new} is up to date" in current.stdout
