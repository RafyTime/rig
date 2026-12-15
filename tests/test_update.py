"""Pull Rig from a test repository and apply dotfiles and skills with real chezmoi."""

import json
import os
from pathlib import Path

from helpers import (
    fake_bunx,
    git,
    needs_chezmoi,
    read_downloads,
    rig,
    write_upstream_skill,
)


def publish(upstream: Path, configuration: str, custom_skill: str | None = None) -> str:
    (upstream / "home/dot_example").write_text(configuration)
    if custom_skill is not None:
        (upstream / "agents/skills/mine/SKILL.md").write_text(custom_skill)
    git("commit", "--quiet", "--all", "--message", configuration, cwd=upstream)
    return git("rev-parse", "HEAD", cwd=upstream)


@needs_chezmoi
def test_update_pulls_then_applies_and_syncs_without_refreshing_downloads(
    tmp_path: Path,
):
    upstream, checkout = tmp_path / "upstream", tmp_path / "rig"
    home, elsewhere, tools = tmp_path / "home", tmp_path / "cwd", tmp_path / "bin"
    for directory in (
        upstream / "agents/skills/mine",
        upstream / "home",
        elsewhere,
        tools,
    ):
        directory.mkdir(parents=True)
    (upstream / ".chezmoiroot").write_text("home\n")
    manifest = {
        "version": 1,
        "sources": [
            {"source": "owner/pack", "skills": ["one"]},
            {"source": "./agents/skills", "skills": ["mine"]},
        ],
    }
    (upstream / "agents/skills.json").write_text(json.dumps(manifest))
    (upstream / "agents/skills/mine/SKILL.md").write_text("custom v1")
    (upstream / "home/dot_example").write_text("configuration")
    git("init", "--quiet", cwd=upstream)
    git("add", ".", cwd=upstream)
    git("commit", "--quiet", "--message", "Initial", cwd=upstream)
    git("clone", "--quiet", str(upstream), str(checkout), cwd=tmp_path)

    config = home / ".config/chezmoi/chezmoi.json"
    config.parent.mkdir(parents=True)
    config.write_text(
        json.dumps({"sourceDir": str(checkout), "workingTree": str(checkout)})
    )
    fake_bunx(tools)
    write_upstream_skill(tools, "one", "downloaded v1")
    installed_downloaded = home / ".agents/skills/one/SKILL.md"
    installed_custom = home / ".agents/skills/mine/SKILL.md"
    environment = {
        key: value for key, value in os.environ.items() if not key.startswith("XDG_")
    }
    environment.update(
        HOME=str(home),
        USERPROFILE=str(home),
        PATH=os.pathsep.join([str(tools), os.environ.get("PATH", "")]),
    )

    for flag in ("--dry-run", "-n"):
        dry = rig("update", flag, cwd=elsewhere, env=environment)
        assert dry.returncode == 0, dry.stdout + dry.stderr
        assert "Skills sync plan:" in dry.stdout
        assert "would install one" in dry.stdout
        assert "would install mine" in dry.stdout
        assert not (home / ".example").exists()
        assert not installed_downloaded.exists()
        assert not installed_custom.exists()
        assert read_downloads(tools) == []

    applied = rig("apply", cwd=elsewhere, env=environment)

    assert applied.returncode == 0, applied.stdout + applied.stderr
    assert installed_downloaded.read_text() == "downloaded v1"
    assert installed_custom.read_text() == "custom v1"
    assert read_downloads(tools) == [["one"]]

    write_upstream_skill(tools, "one", "downloaded v2")
    head = publish(upstream, "pulled only", custom_skill="custom v2")

    pulled = rig("update", "--no-apply", cwd=elsewhere, env=environment)

    assert pulled.returncode == 0, pulled.stdout + pulled.stderr
    assert git("rev-parse", "HEAD", cwd=checkout) == head
    assert (home / ".example").read_text() == "configuration"
    assert installed_custom.read_text() == "custom v1"
    assert "Skills sync" not in pulled.stdout + pulled.stderr

    head = publish(upstream, "pulled and applied")

    updated = rig("update", cwd=elsewhere, env=environment)

    assert updated.returncode == 0, updated.stdout + updated.stderr
    assert git("rev-parse", "HEAD", cwd=checkout) == head
    assert (home / ".example").read_text() == "pulled and applied"
    assert updated.stdout.count("Skills sync:") == 1
    assert installed_downloaded.read_text() == "downloaded v1"
    assert installed_custom.read_text() == "custom v2"
    assert read_downloads(tools) == [["one"]]
