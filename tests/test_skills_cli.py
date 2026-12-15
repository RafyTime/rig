"""Run `rig skills` against a temporary checkout, home, and fake skill downloads.

Detailed reconciliation rules live in test_skills.py; these tests check the public
CLI subprocess seam: chezmoi inspection, native execution without uv, Rich output,
confirmation prompts, and error reporting.
"""

import json
import os
from pathlib import Path

import pytest
from helpers import (
    fake_bunx,
    fake_python_tool,
    fake_tool,
    needs_chezmoi,
    read_downloads,
    rig,
    write_upstream_skill,
)


class Device:
    def __init__(self, base: Path):
        self.checkout, self.home, self.cwd = base / "rig", base / "home", base / "cwd"
        self.tools = base / "tools"
        for directory in (
            self.cwd,
            self.tools,
            self.checkout / "agents",
            self.checkout / "home",
        ):
            directory.mkdir(parents=True)
        (self.checkout / ".chezmoiroot").write_text("home\n")
        config = self.make(self.home / ".config/chezmoi") / "chezmoi.json"
        config.write_text(
            json.dumps(
                {"sourceDir": str(self.checkout), "workingTree": str(self.checkout)}
            )
        )
        fake_bunx(self.tools)
        self.env = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith("XDG_")
        }
        self.env.update(
            HOME=str(self.home),
            USERPROFILE=str(self.home),
            PATH=os.pathsep.join([str(self.tools), os.environ["PATH"]]),
        )

    @staticmethod
    def make(directory: Path) -> Path:
        directory.mkdir(parents=True, exist_ok=True)
        return directory

    def select(self, downloaded: list[str], custom: list[str]) -> None:
        manifest = {
            "version": 1,
            "sources": [
                {"source": "owner/pack", "skills": downloaded},
                {"source": "./agents/skills", "skills": custom},
            ],
        }
        (self.checkout / "agents/skills.json").write_text(json.dumps(manifest))

    def upstream(self, name: str, content: str) -> None:
        write_upstream_skill(self.tools, name, content)

    def custom(self, name: str, content: str) -> None:
        skill = self.make(self.checkout / "agents/skills" / name)
        (skill / "SKILL.md").write_text(content)

    def installed(self, name: str, agent: str = ".agents") -> str | None:
        skill = self.home / agent / "skills" / name / "SKILL.md"
        return skill.read_text() if skill.exists() else None

    def downloads(self) -> list[list[str]]:
        return read_downloads(self.tools)

    def rig(
        self,
        *args: str,
        env: dict[str, str] | None = None,
        input_text: str | None = None,
    ):
        return rig(
            "skills",
            *args,
            cwd=self.cwd,
            env=self.env if env is None else env,
            input_text=input_text,
        )


@pytest.fixture
def device(tmp_path: Path) -> Device:
    return Device(tmp_path)


def _fake_chezmoi_config(tools: Path, checkout: Path, dest: Path) -> None:
    fake_python_tool(
        tools,
        "chezmoi",
        "import json, sys\n"
        'if sys.argv[1:] != ["dump-config", "--format", "json"]:\n'
        '    sys.exit(f"unexpected args: {sys.argv[1:]}")\n'
        f'print(json.dumps({{"workingTree": {str(checkout)!r}, "destDir": {str(dest)!r}}}))\n',
    )


@needs_chezmoi
def test_sync_restores_missing_selections_and_refreshes_custom_but_keeps_downloads(
    device: Device,
):
    device.select(["one"], ["mine"])
    device.upstream("one", "one v1")
    device.custom("mine", "mine v1")

    first = device.rig("sync")

    assert first.returncode == 0, first.stdout + first.stderr
    assert first.stderr == ""
    assert "\x1b[" not in first.stdout
    assert "Skills sync: 2 selected across .agents and .claude." in first.stdout
    assert "installed one" in first.stdout
    assert "installed one (.claude)" in first.stdout
    assert "installed mine" in first.stdout
    assert "INSTALLED" not in first.stdout
    assert device.installed("one") == device.installed("one", ".claude") == "one v1"
    assert device.installed("mine") == "mine v1"

    noop = device.rig("sync")

    assert noop.returncode == 0, noop.stdout + noop.stderr
    assert noop.stdout.splitlines() == [
        "Skills sync: 2 selected across .agents and .claude; up to date."
    ]
    assert noop.stderr == ""

    device.select(["one", "two"], ["mine"])
    device.upstream("one", "one v2")
    device.upstream("two", "two v1")
    device.custom("mine", "mine v2")

    second = device.rig("sync")

    assert second.returncode == 0, second.stdout + second.stderr
    assert "installed two" in second.stdout
    assert "updated mine" in second.stdout
    assert "one" not in second.stdout
    assert device.installed("one") == "one v1"
    assert device.installed("two") == "two v1"
    assert device.installed("mine") == device.installed("mine", ".claude") == "mine v2"
    assert device.downloads() == [["one"], ["two"]]


@needs_chezmoi
def test_update_refreshes_selected_downloads_and_keeps_ownership_protections(
    device: Device,
):
    device.select(["one", "two"], [])
    device.upstream("one", "one v1")
    device.upstream("two", "two v1")
    assert device.rig("sync").returncode == 0
    unlisted = device.make(device.home / ".agents/skills/unlisted") / "SKILL.md"
    unlisted.write_text("mine")
    (device.home / ".claude/skills/two/SKILL.md").write_text("local edit")
    device.upstream("one", "one v2")
    device.upstream("two", "two v2")

    result = device.rig("update")

    assert result.returncode == 1
    assert "1 incomplete." in result.stdout
    assert "updated one" in result.stdout
    assert "updated one (.claude)" in result.stdout
    assert "updated two" in result.stdout
    assert "error" not in result.stdout.lower()
    assert "error two (.claude): local edits detected" in result.stderr
    assert "\x1b[" not in result.stdout + result.stderr
    assert device.installed("one") == device.installed("one", ".claude") == "one v2"
    assert device.installed("two") == "two v2"
    assert device.installed("two", ".claude") == "local edit"
    assert unlisted.read_text() == "mine"


@needs_chezmoi
def test_update_filters_to_named_skills_and_rejects_unknown(device: Device):
    device.select(["one", "two"], [])
    device.upstream("one", "one v1")
    device.upstream("two", "two v1")
    assert device.rig("sync").returncode == 0
    device.upstream("one", "one v2")
    device.upstream("two", "two v2")

    targeted = device.rig("update", "one")

    assert targeted.returncode == 0, targeted.stdout + targeted.stderr
    assert "updated one" in targeted.stdout
    assert "updated one (.claude)" in targeted.stdout
    assert "two" not in targeted.stdout
    assert device.installed("one") == device.installed("one", ".claude") == "one v2"
    assert device.installed("two") == device.installed("two", ".claude") == "two v1"
    assert device.downloads() == [["one", "two"], ["one"]]

    unknown = device.rig("update", "nope")

    assert unknown.returncode == 1
    assert unknown.stdout == ""
    assert "Error: unknown or unselected skill: nope" in unknown.stderr
    assert "\x1b[" not in unknown.stderr
    assert device.downloads() == [["one", "two"], ["one"]]


@needs_chezmoi
def test_dry_runs_plan_without_modifying_installed_copies(device: Device):
    device.select(["one", "two"], [])
    device.upstream("one", "one v1")
    device.upstream("two", "two v1")

    sync_plan = device.rig("sync", "--dry-run")

    assert sync_plan.returncode == 0, sync_plan.stdout + sync_plan.stderr
    assert "Skills sync plan:" in sync_plan.stdout
    assert "would install one" in sync_plan.stdout
    assert "would install two" in sync_plan.stdout
    assert "WOULD" not in sync_plan.stdout
    assert device.downloads() == []
    assert not (device.home / ".agents").exists()
    assert not (device.home / ".local").exists()

    assert device.rig("sync").returncode == 0
    device.upstream("one", "one v2")

    update_plan = device.rig("update", "--dry-run")

    assert update_plan.returncode == 0, update_plan.stdout + update_plan.stderr
    assert "Skills update plan:" in update_plan.stdout
    assert "would update one" in update_plan.stdout
    assert "would update one (.claude)" in update_plan.stdout
    assert "two" not in update_plan.stdout
    assert device.installed("one") == device.installed("one", ".claude") == "one v1"
    assert device.installed("two") == device.installed("two", ".claude") == "two v1"


@needs_chezmoi
def test_sync_adopts_matching_existing_copies_only_when_asked(device: Device):
    device.select([], ["mine"])
    device.custom("mine", "mine v1")
    for agent in (".agents", ".claude"):
        existing = device.make(device.home / agent / "skills/mine") / "SKILL.md"
        existing.write_text("mine v1")

    refused = device.rig("sync")
    plan = device.rig("sync", "--adopt-existing", "--dry-run")

    assert refused.returncode == 1
    assert "error" not in refused.stdout.lower()
    assert "unmanaged installation" in refused.stderr
    assert plan.returncode == 0, plan.stdout + plan.stderr
    assert "would adopt mine" in plan.stdout
    assert not (device.home / ".local/state/rig/skills.json").exists()

    adopted = device.rig("sync", "--adopt-existing")

    assert adopted.returncode == 0, adopted.stdout + adopted.stderr
    assert "adopted mine" in adopted.stdout
    assert "adopted mine (.claude)" in adopted.stdout
    assert device.rig("sync").returncode == 0


@needs_chezmoi
def test_pending_removals_preserve_when_unattended_or_declined_and_remove_when_confirmed(
    device: Device,
):
    device.select([], ["mine"])
    device.custom("mine", "mine v1")
    assert device.rig("sync").returncode == 0

    device.select([], [])
    unattended = device.rig("sync", input_text="")

    assert unattended.returncode == 1
    assert "pending removal mine" in unattended.stdout
    assert "pending removal mine (.claude)" in unattended.stdout
    assert device.installed("mine") == "mine v1"
    assert device.installed("mine", ".claude") == "mine v1"

    interactive_env = dict(device.env, TTY_INTERACTIVE="1")
    declined = device.rig("sync", env=interactive_env, input_text="n\n")

    assert declined.returncode == 1
    assert "Remove these managed skills?" in declined.stderr
    assert "pending removal mine" in declined.stdout
    assert device.installed("mine") == "mine v1"

    confirmed = device.rig("sync", env=interactive_env, input_text="y\n")

    assert confirmed.returncode == 0, confirmed.stdout + confirmed.stderr
    assert "Remove these managed skills?" in confirmed.stderr
    assert "removed mine" in confirmed.stdout
    assert "removed mine (.claude)" in confirmed.stdout
    assert device.installed("mine") is None
    assert device.installed("mine", ".claude") is None


def test_missing_chezmoi_stops_with_plain_recovery_step(tmp_path: Path):
    # An empty home, so a chezmoi installed by `rig init` cannot satisfy rig.
    home = str(tmp_path / "home")
    result = rig(
        "skills",
        "sync",
        env=dict(os.environ, PATH=str(tmp_path), HOME=home, USERPROFILE=home),
    )

    assert result.returncode == 1
    assert result.stdout == ""
    assert "Error: rig skills sync needs chezmoi" in result.stderr
    assert "Run rig init to install it" in result.stderr
    assert "\x1b[" not in result.stderr


def test_missing_bunx_during_download_stops_with_dependency_error_and_install_url(
    tmp_path: Path,
):
    tools = tmp_path / "bin"
    checkout = tmp_path / "checkout"
    dest = tmp_path / "dest"
    tools.mkdir()
    (checkout / "agents" / "skills" / "mine").mkdir(parents=True)
    (checkout / "agents" / "skills" / "mine" / "SKILL.md").write_text("custom v1")
    dest.mkdir()
    (checkout / "agents" / "skills.json").write_text(
        json.dumps(
            {
                "version": 1,
                "sources": [
                    {"source": "./agents/skills", "skills": ["mine"]},
                    {"source": "owner/pack", "skills": ["one"]},
                ],
            }
        )
    )
    _fake_chezmoi_config(tools, checkout, dest)

    # PATH contains only fake chezmoi (no uv, no bunx).
    result = rig(
        "skills",
        "sync",
        env=dict(
            os.environ,
            PATH=str(tools),
            HOME=str(dest),
            USERPROFILE=str(dest),
        ),
    )

    assert result.returncode == 1
    assert result.stdout == ""
    assert "Error: rig skills sync needs bunx to download skills" in result.stderr
    assert "https://bun.sh/docs/installation" in result.stderr
    assert "\x1b[" not in result.stderr
    assert not (dest / ".agents").exists()
    assert not (dest / ".claude").exists()


def test_skills_sync_runs_natively_without_uv_on_path(tmp_path: Path):
    tools = tmp_path / "bin"
    checkout = tmp_path / "checkout"
    dest = tmp_path / "dest"
    tools.mkdir()
    (checkout / "agents" / "skills" / "mine").mkdir(parents=True)
    dest.mkdir()
    (checkout / "agents" / "skills" / "mine" / "SKILL.md").write_text("custom v1")
    (checkout / "agents" / "skills.json").write_text(
        json.dumps(
            {
                "version": 1,
                "sources": [
                    {"source": "owner/pack", "skills": ["one"]},
                    {"source": "./agents/skills", "skills": ["mine"]},
                ],
            }
        )
    )
    _fake_chezmoi_config(tools, checkout, dest)
    fake_bunx(tools)
    write_upstream_skill(tools, "one", "downloaded v1")

    # PATH has only fake chezmoi and fake bunx — no uv and no agents/skills.py.
    result = rig(
        "skills",
        "sync",
        env=dict(
            os.environ,
            PATH=str(tools),
            HOME=str(dest),
            USERPROFILE=str(dest),
        ),
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert "installed one" in result.stdout
    assert "installed mine" in result.stdout
    assert (dest / ".agents/skills/one/SKILL.md").read_text() == "downloaded v1"
    assert (dest / ".agents/skills/mine/SKILL.md").read_text() == "custom v1"
    assert (dest / ".claude/skills/one/SKILL.md").read_text() == "downloaded v1"
    assert (dest / ".claude/skills/mine/SKILL.md").read_text() == "custom v1"


def test_fatal_skills_errors_use_standard_error_format(tmp_path: Path):
    tools = tmp_path / "bin"
    checkout = tmp_path / "checkout"
    dest = tmp_path / "dest"
    tools.mkdir()
    (checkout / "agents").mkdir(parents=True)
    dest.mkdir()
    _fake_chezmoi_config(tools, checkout, dest)
    env = dict(os.environ, PATH=str(tools), HOME=str(dest), USERPROFILE=str(dest))

    # Missing manifest (uninitialized checkout).
    missing = rig("skills", "sync", env=env)
    assert missing.returncode == 1
    assert missing.stdout == ""
    assert "Error: could not find skill selection manifest" in missing.stderr
    assert "rig init" in missing.stderr

    # Invalid manifest.
    manifest = checkout / "agents" / "skills.json"
    manifest.write_text('{"version": 2, "sources": []}')
    invalid = rig("skills", "sync", env=env)
    assert invalid.returncode == 1
    assert invalid.stdout == ""
    assert "Error: expected manifest version 1" in invalid.stderr

    # Corrupted ownership state.
    manifest.write_text('{"version": 1, "sources": []}')
    state_file = dest / ".local/state/rig/skills.json"
    state_file.parent.mkdir(parents=True, exist_ok=True)
    state_file.write_text('{"version": 99, "skills": {}}')
    corrupted = rig("skills", "sync", env=env)
    assert corrupted.returncode == 1
    assert corrupted.stdout == ""
    assert "Error: invalid local state" in corrupted.stderr

    # Stale writer lock.
    state_file.unlink()
    lock = state_file.with_suffix(".lock")
    lock.write_text("another process")
    locked = rig("skills", "sync", env=env)
    assert locked.returncode == 1
    assert locked.stdout == ""
    assert "Error: Another sync or stale lock exists" in locked.stderr
    assert lock.read_text() == "another process"


def test_unresolvable_checkout_stops_with_recovery_step(tmp_path: Path):
    fake_tool(tmp_path, "chezmoi", exit_code=1)

    result = rig("skills", "update", env=dict(os.environ, PATH=str(tmp_path)))

    assert result.returncode == 1
    assert "dump-config" in result.stderr
    assert "chezmoi doctor" in result.stderr
    assert "Traceback" not in result.stderr


def test_unreadable_checkout_paths_stop_with_recovery_step(tmp_path: Path):
    fake_tool(tmp_path, "chezmoi")  # Echoes its arguments instead of JSON.

    result = rig("skills", "sync", env=dict(os.environ, PATH=str(tmp_path)))

    assert result.returncode == 1
    assert "rig skills sync could not read" in result.stderr
    assert "chezmoi doctor" in result.stderr
    assert "Traceback" not in result.stderr


def test_invalid_utf8_chezmoi_output_stops_with_recovery_step(tmp_path: Path):
    fake_python_tool(
        tmp_path,
        "chezmoi",
        "import sys\nsys.stdout.buffer.write(b'\\xff\\xfe')\n",
    )

    result = rig("skills", "sync", env=dict(os.environ, PATH=str(tmp_path)))

    assert result.returncode == 1
    assert "chezmoi doctor" in result.stderr
    assert "Traceback" not in result.stderr


def test_skills_help_exposes_sync_and_update_subcommands():
    group = rig("skills", "--help")
    sync_help = rig("skills", "sync", "--help")
    update_help = rig("skills", "update", "--help")

    assert group.returncode == 0, group.stderr
    assert "sync" in group.stdout and "update" in group.stdout
    assert sync_help.returncode == 0, sync_help.stderr
    assert "--dry-run" in sync_help.stdout and "--adopt-existing" in sync_help.stdout
    assert update_help.returncode == 0, update_help.stderr
    assert "[skills]..." in update_help.stdout and "--dry-run" in update_help.stdout
