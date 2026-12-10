"""Exercise the actual after-script in an isolated chezmoi source and home."""

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).parents[1]


# CI provisions both tools, so a missing one fails there instead of skipping.
@unittest.skipUnless(
    os.environ.get("CI") or (shutil.which("chezmoi") and shutil.which("uv")),
    "chezmoi and uv required",
)
class ChezmoiTest(unittest.TestCase):
    def test_apply_refreshes_custom_skills_and_runs_even_without_manifest_changes(self):
        with tempfile.TemporaryDirectory(prefix="rig-integration-") as temporary:
            base = Path(temporary)
            repo, home = base / "repo with spaces", base / "home"
            home.mkdir()
            (repo / "agents/skills/mine").mkdir(parents=True)
            (repo / "home/.chezmoiscripts").mkdir(parents=True)
            (repo / ".chezmoiroot").write_text("home\n")
            shutil.copy2(REPO / "agents/skills.py", repo / "agents/skills.py")
            for hook in (REPO / "home/.chezmoiscripts").iterdir():
                shutil.copy2(hook, repo / "home/.chezmoiscripts" / hook.name)
            manifest = {
                "version": 1,
                "sources": [{"source": "./agents/skills", "skills": ["mine"]}],
            }
            (repo / "agents/skills.json").write_text(json.dumps(manifest))
            source = repo / "agents/skills/mine/SKILL.md"
            source.write_text("original")
            (repo / "home/ordinary.txt").write_text("configuration")
            config = base / "config.json"
            config.write_text("{}")
            # The hooks must keep working for devices without the rig CLI. A
            # directory that also holds a tool the hook needs stays, so a shared
            # ~/.local/bin weakens this check locally; CI keeps the tools apart.
            path = os.pathsep.join(
                entry
                for entry in os.environ.get("PATH", "").split(os.pathsep)
                if not shutil.which("rig", path=entry)
                or shutil.which("uv", path=entry)
                or shutil.which("chezmoi", path=entry)
            )
            environment = dict(
                os.environ, PATH=path, UV_CACHE_DIR=str(base / "uv-cache")
            )
            command = [
                "chezmoi",
                "--source",
                str(repo),
                "--working-tree",
                str(repo),
                "--destination",
                str(home),
                "--config",
                str(config),
                "--persistent-state",
                str(base / "state.boltdb"),
                "apply",
            ]

            def apply():
                return subprocess.run(
                    command,
                    env=environment,
                    capture_output=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=60,
                    check=False,
                )

            first = apply()
            self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
            installed = home / ".agents/skills/mine"
            self.assertEqual((installed / "SKILL.md").read_text(), "original")
            shutil.rmtree(installed)
            source.write_text("edited in rig")
            second = apply()
            self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
            self.assertEqual((installed / "SKILL.md").read_text(), "edited in rig")
            (installed / "SKILL.md").write_text("local conflict")
            (repo / "home/ordinary.txt").write_text("updated configuration")
            conflict = apply()
            self.assertNotEqual(conflict.returncode, 0)
            self.assertEqual((installed / "SKILL.md").read_text(), "local conflict")
            self.assertEqual(
                (home / "ordinary.txt").read_text(), "updated configuration"
            )

    def test_apply_renders_antigravity_instructions_and_skills_manifest(self):
        with tempfile.TemporaryDirectory(prefix="rig-antigravity-") as temporary:
            base = Path(temporary)
            home = base / "home with spaces"
            home.mkdir()
            config = base / "config.json"
            config.write_text("{}")
            result = subprocess.run(
                [
                    "chezmoi",
                    "--source",
                    str(REPO),
                    "--working-tree",
                    str(REPO),
                    "--destination",
                    str(home),
                    "--config",
                    str(config),
                    "--persistent-state",
                    str(base / "state.boltdb"),
                    "apply",
                    "--exclude",
                    "scripts",
                ],
                capture_output=True,
                encoding="utf-8",
                errors="replace",
                timeout=60,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            expected_instructions = (REPO / "agents/AGENTS.md").read_text(
                encoding="utf-8"
            )
            rendered_instructions = (home / ".gemini/GEMINI.md").read_text(
                encoding="utf-8"
            )
            self.assertEqual(rendered_instructions, expected_instructions)
            manifest = json.loads(
                (home / ".gemini/config/skills.json").read_text(encoding="utf-8")
            )
            entries = manifest.get("entries")
            self.assertIsInstance(entries, list)
            self.assertEqual(len(entries), 1)
            skills_path = Path(entries[0]["path"])
            self.assertTrue(skills_path.is_absolute())
            self.assertEqual(skills_path.resolve(), (home / ".agents/skills").resolve())


if __name__ == "__main__":
    unittest.main()
