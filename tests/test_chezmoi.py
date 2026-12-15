"""Exercise chezmoi dotfile templates in an isolated source and home."""

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).parents[1]


# CI provisions chezmoi, so a missing binary fails there instead of skipping.
@unittest.skipUnless(
    os.environ.get("CI") or shutil.which("chezmoi"),
    "chezmoi required",
)
class ChezmoiTest(unittest.TestCase):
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
