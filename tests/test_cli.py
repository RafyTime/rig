"""Exercise the public rig commands as a separate process."""

import json
import os
import shutil
import subprocess
import tomllib
from pathlib import Path

import pytest
from helpers import (
    RECORDING_SKILLS_ENGINE,
    REPO,
    fake_python_tool,
    fake_tool,
    git,
    needs_chezmoi,
    needs_chezmoi_and_uv,
    rig,
)


def test_version_names_the_installed_cli():
    result = rig("--version")
    assert result.returncode == 0, result.stderr
    assert result.stdout.startswith("rig ")


def test_help_lists_dotfile_commands():
    result = rig("--help")
    assert result.returncode == 0, result.stderr
    assert "diff" in result.stdout and "apply" in result.stdout
    assert "\x1b[" not in result.stdout


@pytest.mark.parametrize(
    ("command", "delegated"),
    [
        (["diff"], "diff --exclude scripts"),
        (["apply"], "apply --exclude scripts"),
        (["update"], "update --exclude scripts"),
        (["update", "--no-apply"], "update --exclude scripts --apply=false"),
    ],
)
def test_dotfile_commands_delegate_arguments_output_and_exit_code(
    tmp_path: Path, command: list[str], delegated: str
):
    tools = tmp_path / "bin"
    tools.mkdir()
    fake_tool(tools, "chezmoi", exit_code=7)
    fake_tool(tools, "uv")

    result = rig(
        *command,
        "--exclude",
        "scripts",
        cwd=tmp_path,
        env=dict(os.environ, PATH=str(tools)),
    )

    assert result.returncode == 7
    assert result.stdout.strip() == f"chezmoi {delegated}"


@pytest.mark.skipif(os.name == "nt", reason="POSIX signals")
def test_chezmoi_killed_by_signal_reports_shell_status(tmp_path: Path):
    chezmoi = tmp_path / "chezmoi"
    chezmoi.write_text("#!/bin/sh\nkill -TERM $$\n")
    chezmoi.chmod(0o755)

    result = rig("diff", env=dict(os.environ, PATH=f"{tmp_path}:/bin:/usr/bin"))

    assert result.returncode == 128 + 15


@pytest.mark.parametrize(
    ("command", "present", "missing", "hint"),
    [
        ("diff", [], "chezmoi", "Run rig init to install it"),
        ("apply", [], "chezmoi", "Run rig init to install it"),
        ("update", [], "chezmoi", "Run rig init to install it"),
        ("apply", ["chezmoi"], "uv", "https://docs.astral.sh/uv/"),
        ("update", ["chezmoi"], "uv", "https://docs.astral.sh/uv/"),
    ],
)
def test_missing_dependency_stops_with_plain_recovery_step(
    tmp_path: Path, command: str, present: list[str], missing: str, hint: str
):
    for tool in present:
        fake_tool(tmp_path, tool)

    # An empty home, so a chezmoi installed by `rig init` cannot satisfy rig.
    home = str(tmp_path / "home")
    result = rig(
        command, env=dict(os.environ, PATH=str(tmp_path), HOME=home, USERPROFILE=home)
    )

    assert result.returncode == 1
    assert result.stdout == ""
    assert f"rig {command} needs {missing}" in result.stderr
    assert hint in result.stderr
    assert "\x1b[" not in result.stderr


def test_pull_only_update_does_not_need_the_skill_sync_hook(tmp_path: Path):
    fake_tool(tmp_path, "chezmoi")

    result = rig("update", "--no-apply", env=dict(os.environ, PATH=str(tmp_path)))

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "chezmoi update --apply=false"


def test_pull_only_update_cannot_be_overridden_into_an_apply(tmp_path: Path):
    fake_tool(tmp_path, "chezmoi")

    result = rig(
        "update", "--no-apply", "--apply=true", env=dict(os.environ, PATH=str(tmp_path))
    )

    assert result.returncode == 0, result.stderr
    # chezmoi takes the last value given for a flag.
    assert result.stdout.strip() == "chezmoi update --apply=true --apply=false"


def test_chezmoi_that_cannot_start_stops_with_plain_recovery_step(tmp_path: Path):
    broken = tmp_path / ("chezmoi.exe" if os.name == "nt" else "chezmoi")
    broken.write_bytes(b"not an executable")
    broken.chmod(0o755)

    result = rig("diff", env=dict(os.environ, PATH=str(tmp_path)))

    assert result.returncode == 1
    assert "rig diff could not start chezmoi" in result.stderr
    assert "https://www.chezmoi.io/install/" in result.stderr
    assert "Traceback" not in result.stderr


@needs_chezmoi_and_uv
def test_diff_previews_and_each_apply_syncs_skills_once_from_outside_checkout(
    tmp_path: Path,
):
    checkout, home, elsewhere = tmp_path / "rig", tmp_path / "home", tmp_path / "cwd"
    elsewhere.mkdir()
    (checkout / "agents").mkdir(parents=True)
    (checkout / ".chezmoiroot").write_text("home\n")
    shutil.copytree(REPO / "home/.chezmoiscripts", checkout / "home/.chezmoiscripts")
    (checkout / "agents/skills.py").write_text(RECORDING_SKILLS_ENGINE)
    (checkout / "agents/skills.json").write_text(
        json.dumps({"version": 1, "sources": []})
    )
    (checkout / "home/dot_example").write_text("configuration")
    config = home / ".config/chezmoi/chezmoi.json"
    config.parent.mkdir(parents=True)
    config.write_text(
        json.dumps({"sourceDir": str(checkout), "workingTree": str(checkout)})
    )
    environment = {
        key: value for key, value in os.environ.items() if not key.startswith("XDG_")
    }
    environment.update(
        HOME=str(home), USERPROFILE=str(home), UV_CACHE_DIR=str(tmp_path / "uv")
    )
    sync_calls = checkout / "agents/sync-calls.log"

    preview = rig("diff", cwd=elsewhere, env=environment)

    assert preview.returncode == 0, preview.stdout + preview.stderr
    assert "example" in preview.stdout
    assert not (home / ".example").exists()
    assert not sync_calls.exists()

    applied = rig("apply", cwd=elsewhere, env=environment)

    assert applied.returncode == 0, applied.stdout + applied.stderr
    assert (home / ".example").read_text() == "configuration"
    [call] = map(json.loads, sync_calls.read_text().splitlines())
    assert call[:2] == ["sync", "--home"]
    assert Path(call[2]) == home

    (checkout / "home/dot_example").write_text("updated configuration")
    preview = rig("diff", cwd=elsewhere, env=environment)

    assert preview.returncode == 0, preview.stdout + preview.stderr
    assert "updated configuration" in preview.stdout
    assert (home / ".example").read_text() == "configuration"
    assert len(sync_calls.read_text().splitlines()) == 1

    applied = rig("apply", cwd=elsewhere, env=environment)

    assert applied.returncode == 0, applied.stdout + applied.stderr
    assert (home / ".example").read_text() == "updated configuration"
    assert len(sync_calls.read_text().splitlines()) == 2


@needs_chezmoi
def test_diff_shows_up_to_date_skills_summary_alongside_dotfile_diff(tmp_path: Path):
    checkout, home, elsewhere = tmp_path / "rig", tmp_path / "home", tmp_path / "cwd"
    elsewhere.mkdir()
    (checkout / "agents/skills/mine").mkdir(parents=True)
    (checkout / "home").mkdir(parents=True)
    (checkout / ".chezmoiroot").write_text("home\n")
    (checkout / "agents/skills/mine/SKILL.md").write_text("custom v1")
    (checkout / "agents/skills.json").write_text(
        json.dumps(
            {
                "version": 1,
                "sources": [{"source": "./agents/skills", "skills": ["mine"]}],
            }
        )
    )
    (checkout / "home/dot_example").write_text("pending dotfile")
    config = home / ".config/chezmoi/chezmoi.json"
    config.parent.mkdir(parents=True)
    config.write_text(
        json.dumps({"sourceDir": str(checkout), "workingTree": str(checkout)})
    )
    environment = {
        key: value for key, value in os.environ.items() if not key.startswith("XDG_")
    }
    environment.update(HOME=str(home), USERPROFILE=str(home))

    synced = rig("skills", "sync", cwd=elsewhere, env=environment)
    assert synced.returncode == 0, synced.stdout + synced.stderr

    preview = rig("diff", cwd=elsewhere, env=environment)

    assert preview.returncode == 0, preview.stdout + preview.stderr
    assert "pending dotfile" in preview.stdout
    assert (
        "Skills sync plan: 1 selected across .agents and .claude; up to date."
        in preview.stdout
    )
    assert preview.stderr == ""
    assert "\x1b[" not in preview.stdout
    assert not (home / ".example").exists()


def _fake_chezmoi_for_diff(
    tools: Path,
    checkout: Path,
    dest: Path,
    *,
    diff_exit: int = 0,
    calls_log: Path | None = None,
) -> None:
    log_line = (
        f"with open({str(calls_log)!r}, 'a', encoding='utf-8') as f:\n"
        "    f.write(json.dumps(sys.argv[1:]) + '\\n')\n"
        if calls_log is not None
        else ""
    )
    fake_python_tool(
        tools,
        "chezmoi",
        "import json, sys\n"
        f"{log_line}"
        'if sys.argv[1:2] == ["diff"]:\n'
        '    print("chezmoi", *sys.argv[1:])\n'
        f"    sys.exit({diff_exit})\n"
        'if sys.argv[1:] == ["dump-config", "--format", "json"]:\n'
        f'    print(json.dumps({{"workingTree": {str(checkout)!r}, "destDir": {str(dest)!r}}}))\n'
        "    sys.exit(0)\n"
        'sys.exit(f"unexpected args: {sys.argv[1:]}")\n',
    )


def test_diff_lists_planned_skill_changes_without_downloading_or_writing(
    tmp_path: Path,
):
    tools = tmp_path / "bin"
    checkout = tmp_path / "checkout"
    home = tmp_path / "home"
    tools.mkdir()
    home.mkdir()
    (checkout / "agents/skills/mine").mkdir(parents=True)
    (checkout / "agents/skills/dropped").mkdir(parents=True)
    (checkout / "agents/skills/mine/SKILL.md").write_text("mine v1")
    (checkout / "agents/skills/dropped/SKILL.md").write_text("dropped v1")
    (checkout / "agents/skills.json").write_text(
        json.dumps(
            {
                "version": 1,
                "sources": [
                    {"source": "./agents/skills", "skills": ["mine", "dropped"]}
                ],
            }
        )
    )
    _fake_chezmoi_for_diff(tools, checkout, home)
    # PATH has only fake chezmoi — no uv and no bunx.
    env = dict(os.environ, PATH=str(tools), HOME=str(home), USERPROFILE=str(home))

    synced = rig("skills", "sync", cwd=tmp_path, env=env)
    assert synced.returncode == 0, synced.stdout + synced.stderr

    (checkout / "agents/skills/mine/SKILL.md").write_text("mine v2")
    (checkout / "agents/skills.json").write_text(
        json.dumps(
            {
                "version": 1,
                "sources": [
                    {"source": "owner/pack", "skills": ["fresh"]},
                    {"source": "./agents/skills", "skills": ["mine"]},
                ],
            }
        )
    )
    agents_state = (home / ".local/state/rig/skills.json").read_text()
    claude_state = (home / ".local/state/rig/claude-skills.json").read_text()

    preview = rig("diff", cwd=tmp_path, env=env)

    assert preview.returncode == 0, preview.stdout + preview.stderr
    assert preview.stderr == ""
    assert "\x1b[" not in preview.stdout
    assert "chezmoi diff" in preview.stdout
    assert "Skills sync plan: 2 selected across .agents and .claude." in preview.stdout
    assert "would install fresh" in preview.stdout
    assert "would install fresh (.claude)" in preview.stdout
    assert "would update mine" in preview.stdout
    assert "would update mine (.claude)" in preview.stdout
    assert "pending removal dropped" in preview.stdout
    assert "pending removal dropped (.claude)" in preview.stdout
    assert not (home / ".agents/skills/fresh").exists()
    assert not (home / ".claude/skills/fresh").exists()
    assert (home / ".agents/skills/mine/SKILL.md").read_text() == "mine v1"
    assert (home / ".claude/skills/mine/SKILL.md").read_text() == "mine v1"
    assert (home / ".agents/skills/dropped/SKILL.md").read_text() == "dropped v1"
    assert (home / ".claude/skills/dropped/SKILL.md").read_text() == "dropped v1"
    assert (home / ".local/state/rig/skills.json").read_text() == agents_state
    assert (home / ".local/state/rig/claude-skills.json").read_text() == claude_state
    assert not (home / ".local/state/rig/skills.lock").exists()


def test_diff_lists_legacy_link_migration_without_modifying_links(tmp_path: Path):
    tools = tmp_path / "bin"
    checkout = tmp_path / "checkout"
    home = tmp_path / "home"
    tools.mkdir()
    home.mkdir()
    (checkout / "agents/skills/mine").mkdir(parents=True)
    (checkout / "agents/skills/mine/SKILL.md").write_text("mine v1")
    (checkout / "agents/skills.json").write_text(
        json.dumps(
            {
                "version": 1,
                "sources": [{"source": "./agents/skills", "skills": ["mine"]}],
            }
        )
    )
    _fake_chezmoi_for_diff(tools, checkout, home)
    env = dict(os.environ, PATH=str(tools), HOME=str(home), USERPROFILE=str(home))

    assert rig("skills", "sync", cwd=tmp_path, env=env).returncode == 0
    claude_skill = home / ".claude/skills/mine"
    shutil.rmtree(claude_skill)
    try:
        claude_skill.symlink_to(home / ".agents/skills/mine", target_is_directory=True)
    except OSError:
        if os.name == "nt":
            pytest.skip("Windows symlink privilege unavailable")
        raise
    (home / ".local/state/rig/claude-skills.json").write_text(
        json.dumps({"version": 1, "skills": {}})
    )
    (home / ".local/state/rig/claude-links.json").write_text(
        json.dumps({"version": 1, "links": ["mine"]})
    )

    preview = rig("diff", cwd=tmp_path, env=env)

    assert preview.returncode == 0, preview.stdout + preview.stderr
    assert "would migrate mine (.claude)" in preview.stdout
    assert claude_skill.is_symlink()


def test_diff_forwards_passthrough_arguments_and_shows_skills_plan(tmp_path: Path):
    tools = tmp_path / "bin"
    checkout = tmp_path / "checkout"
    home = tmp_path / "home"
    tools.mkdir()
    (checkout / "agents").mkdir(parents=True)
    home.mkdir()
    (checkout / "agents/skills.json").write_text(
        json.dumps({"version": 1, "sources": []})
    )
    _fake_chezmoi_for_diff(tools, checkout, home)
    # PATH has only fake chezmoi — no uv and no bunx.
    env = dict(os.environ, PATH=str(tools), HOME=str(home), USERPROFILE=str(home))

    preview = rig("diff", "--exclude", "scripts", cwd=tmp_path, env=env)

    assert preview.returncode == 0, preview.stdout + preview.stderr
    assert preview.stderr == ""
    assert "chezmoi diff --exclude scripts" in preview.stdout
    assert (
        "Skills sync plan: 0 selected across .agents and .claude; up to date."
        in preview.stdout
    )


def test_diff_skips_skills_plan_when_chezmoi_fails(tmp_path: Path):
    tools = tmp_path / "bin"
    checkout = tmp_path / "checkout"
    home = tmp_path / "home"
    calls = tmp_path / "calls.log"
    tools.mkdir()
    checkout.mkdir()
    home.mkdir()
    _fake_chezmoi_for_diff(tools, checkout, home, diff_exit=7, calls_log=calls)
    env = dict(os.environ, PATH=str(tools), HOME=str(home), USERPROFILE=str(home))

    result = rig("diff", cwd=tmp_path, env=env)

    assert result.returncode == 7
    assert "Skills sync plan" not in result.stdout
    assert result.stderr == ""
    assert [json.loads(line) for line in calls.read_text().splitlines()] == [["diff"]]


@pytest.mark.skipif(
    not (os.environ.get("CI") or (shutil.which("git") and shutil.which("uv"))),
    reason="git and uv required",
)
def test_uv_installs_the_cli_from_a_tagged_git_revision(tmp_path: Path):
    expected = tomllib.loads((REPO / "pyproject.toml").read_text())["project"]
    source = tmp_path / "source"
    shutil.copytree(
        REPO / "src", source / "src", ignore=shutil.ignore_patterns("__pycache__")
    )
    shutil.copy2(REPO / "pyproject.toml", source)
    tag = f"v{expected['version']}"

    def run(*command: str, cwd: Path = source):
        result = subprocess.run(
            command,
            cwd=cwd,
            env=dict(
                os.environ,
                UV_TOOL_DIR=str(tmp_path / "tools"),
                UV_TOOL_BIN_DIR=str(tmp_path / "bin"),
            ),
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=300,
            check=False,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        return result

    git("init", "--quiet", cwd=source)
    git("add", ".", cwd=source)
    git("commit", "--quiet", "--message", "Release", cwd=source)
    git("tag", tag, cwd=source)
    run("uv", "tool", "install", f"rig @ git+{source.as_uri()}@{tag}", cwd=tmp_path)

    executable = shutil.which("rig", path=str(tmp_path / "bin"))
    assert executable
    installed = run(executable, "--version", cwd=tmp_path)
    assert installed.stdout.strip() == f"rig {expected['version']}"
