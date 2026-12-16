"""Ownership, edge-case, and failure tests through the `rig.skills` module seam."""

import io
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path

from rich.console import Console

from rig import report as rig_report
from rig import skills


def make_symlink(link: Path, target: Path, *, target_is_directory: bool = True) -> None:
    try:
        link.symlink_to(target, target_is_directory=target_is_directory)
    except OSError as error:
        if getattr(error, "winerror", None) == 1314 and not os.environ.get("CI"):
            raise unittest.SkipTest("Windows symlink privilege unavailable") from error
        raise


def make_junction(link: Path, target: Path) -> None:
    if os.name != "nt":
        raise unittest.SkipTest("Windows junctions only exist on Windows")
    import _winapi

    _winapi.CreateJunction(str(target), str(link))


def render(report: skills.ReconcileReport) -> tuple[str, str]:
    out_buf = io.StringIO()
    err_buf = io.StringIO()
    rig_report.render_skills_report(
        report,
        out=Console(file=out_buf, highlight=False, soft_wrap=True),
        err=Console(file=err_buf, highlight=False, soft_wrap=True),
    )
    return out_buf.getvalue(), err_buf.getvalue()


class SkillsTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.base = Path(self.temporary.name)
        self.home = self.base / "home"
        self.repo = self.base / "repo"
        self.repo.mkdir()
        self.manifest = self.repo / "agents" / "skills.json"
        self.root = self.home / ".agents" / "skills"
        self.claude_root = self.home / ".claude" / "skills"
        self.state_file = self.home / ".local" / "state" / "rig" / "skills.json"
        self.claude_state_file = (
            self.home / ".local" / "state" / "rig" / "claude-skills.json"
        )
        self.set_manifest({"owner/pack": ["one"]})

    def write_json(self, path: Path, value: object) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")

    def read_json(self, path: Path) -> dict:
        return json.loads(path.read_text(encoding="utf-8"))

    def set_manifest(self, sources: dict[str, list[str]] | None = None) -> None:
        self.write_json(
            self.manifest,
            {
                "version": 1,
                "sources": [
                    {"source": source, "skills": names}
                    for source, names in (sources or {}).items()
                ],
            },
        )

    def write_skill(self, path: Path, content: str = "original") -> Path:
        path.mkdir(parents=True, exist_ok=True)
        (path / "SKILL.md").write_text(content, encoding="utf-8")
        return path

    def default_fetch(self, names: list[str], source: str, stage: Path) -> Path:
        return self.stage_skills(names, stage, "original")

    def stage_skills(
        self, names: list[str], stage: Path, content: str = "updated"
    ) -> Path:
        root = stage / ".agents" / "skills"
        for name in names:
            self.write_skill(root / name, content)
        return root

    def run_reconcile(
        self,
        command: skills.Command = "sync",
        *,
        fetch=None,
        confirm=None,
        on_download=None,
        dry_run: bool = False,
        adopt_existing: bool = False,
        only=None,
    ):
        fetch_calls: list[tuple[list[str], str]] = []
        confirm_calls: list[tuple[skills.PendingRemoval, ...]] = []
        fetch_impl = fetch or self.default_fetch
        confirm_impl = confirm if confirm is not None else (lambda _removals: False)

        def recording_fetch(names: list[str], source: str, stage: Path) -> Path:
            fetch_calls.append((list(names), source))
            return fetch_impl(names, source, stage)

        def recording_confirm(removals) -> bool:
            confirm_calls.append(tuple(removals))
            return confirm_impl(removals)

        if command == "sync":
            report = skills.sync(
                self.repo,
                self.home,
                dry_run=dry_run,
                adopt_existing=adopt_existing,
                confirm=recording_confirm,
                on_download=on_download,
                fetcher=recording_fetch,
            )
        else:
            report = skills.update(
                self.repo,
                self.home,
                only=only,
                dry_run=dry_run,
                confirm=recording_confirm,
                on_download=on_download,
                fetcher=recording_fetch,
            )
        return report, fetch_calls, confirm_calls

    def test_missing_installs_existing_sync_is_offline_and_deleted_skill_restores(self):
        report, fetch_calls, _ = self.run_reconcile()
        self.assertEqual(report.exit_code, 0)
        stdout, stderr = render(report)
        self.assertEqual(
            stdout.splitlines(),
            [
                "Skills sync: 1 selected across .agents and .claude.",
                "  installed one",
                "  installed one (.claude)",
            ],
        )
        self.assertEqual(stderr, "")
        self.assertEqual(fetch_calls, [(["one"], "owner/pack")])

        report, fetch_calls, _ = self.run_reconcile()
        self.assertEqual(report.exit_code, 0)
        stdout, stderr = render(report)
        self.assertEqual(
            stdout.splitlines(),
            ["Skills sync: 1 selected across .agents and .claude; up to date."],
        )
        self.assertEqual(stderr, "")
        self.assertEqual(fetch_calls, [])

        shutil.rmtree(self.root / "one")
        report, fetch_calls, _ = self.run_reconcile()
        self.assertEqual(report.exit_code, 0)
        stdout, _ = render(report)
        self.assertEqual(
            stdout.splitlines(),
            [
                "Skills sync: 1 selected across .agents and .claude.",
                "  installed one",
            ],
        )
        self.assertEqual(fetch_calls, [(["one"], "owner/pack")])

    def test_on_download_callback_wraps_each_upstream_fetch(self):
        self.set_manifest({"owner/pack": ["one", "two"], "other/pack": ["three"]})
        events: list[tuple[str, str, list[str]]] = []

        @contextmanager
        def track(source: str, names):
            events.append(("enter", source, list(names)))
            try:
                yield
            finally:
                events.append(("exit", source, list(names)))

        report, _, _ = self.run_reconcile(on_download=track)
        self.assertEqual(report.exit_code, 0)
        self.assertEqual(
            events,
            [
                ("enter", "owner/pack", ["one", "two"]),
                ("exit", "owner/pack", ["one", "two"]),
                ("enter", "other/pack", ["three"]),
                ("exit", "other/pack", ["three"]),
            ],
        )

    def test_claude_copies_preserve_existing_entries_and_batch_removal(self):
        self.write_skill(self.claude_root / "other")
        self.assertEqual(self.run_reconcile()[0].exit_code, 0)
        claude_copy = self.claude_root / "one"
        self.assertTrue(claude_copy.is_dir())
        self.assertFalse(claude_copy.is_symlink())
        self.assertEqual(
            (claude_copy / "SKILL.md").read_text(),
            (self.root / "one" / "SKILL.md").read_text(),
        )

        self.set_manifest()
        report, _, confirm_calls = self.run_reconcile(confirm=lambda _: False)
        self.assertEqual(report.exit_code, 1)
        self.assertEqual(len(confirm_calls), 1)
        self.assertEqual(
            {(item.destination, item.skill) for item in confirm_calls[0]},
            {(".agents", "one"), (".claude", "one")},
        )
        self.assertTrue((self.root / "one").is_dir())
        self.assertTrue(claude_copy.is_dir())

        report, _, confirm_calls = self.run_reconcile(confirm=lambda _: True)
        self.assertEqual(report.exit_code, 0)
        self.assertEqual(len(confirm_calls), 1)
        self.assertEqual(
            {(item.destination, item.skill) for item in confirm_calls[0]},
            {(".agents", "one"), (".claude", "one")},
        )
        self.assertFalse((self.root / "one").exists())
        self.assertFalse(claude_copy.exists())
        self.assertTrue((self.claude_root / "other" / "SKILL.md").exists())

    def test_claude_conflict_is_preserved_and_expected_link_migrates(self):
        self.write_skill(self.claude_root / "one", "independent")
        self.assertEqual(self.run_reconcile()[0].exit_code, 1)
        self.assertEqual(
            (self.claude_root / "one" / "SKILL.md").read_text(), "independent"
        )

        shutil.rmtree(self.claude_root / "one")
        make_symlink(self.claude_root / "one", self.root / "one")
        self.assertEqual(self.run_reconcile()[0].exit_code, 0)
        self.assertFalse((self.claude_root / "one").is_symlink())
        self.assertEqual(
            (self.claude_root / "one" / "SKILL.md").read_text(),
            (self.root / "one" / "SKILL.md").read_text(),
        )

        self.set_manifest()
        report, _, confirm_calls = self.run_reconcile(confirm=lambda _: True)
        self.assertEqual(report.exit_code, 0)
        self.assertEqual(len(confirm_calls), 1)
        self.assertFalse((self.claude_root / "one").exists())

    def test_update_refreshes_selected_only_and_preserves_unlisted(self):
        self.run_reconcile()
        self.write_skill(self.root / "unlisted")

        def newer(names, source, stage):
            for name in names:
                self.write_skill(stage / name, "newer")
            return stage

        report, fetch_calls, _ = self.run_reconcile("update", fetch=newer)
        self.assertEqual(report.exit_code, 0)
        self.assertEqual((self.root / "one" / "SKILL.md").read_text(), "newer")
        self.assertEqual((self.claude_root / "one" / "SKILL.md").read_text(), "newer")
        self.assertEqual(len(fetch_calls), 1)
        stdout, stderr = render(report)
        self.assertIn("updated one", stdout)
        self.assertIn("updated one (.claude)", stdout)
        self.assertNotIn("unlisted", stdout + stderr)
        self.assertTrue((self.root / "unlisted" / "SKILL.md").exists())

    def test_claude_local_edits_survive_shared_update(self):
        self.run_reconcile()
        target = self.claude_root / "one" / "SKILL.md"
        target.write_text("my changes", encoding="utf-8")

        def newer(names, source, stage):
            for name in names:
                self.write_skill(stage / name, "newer")
            return stage

        report, _, _ = self.run_reconcile("update", fetch=newer)
        self.assertEqual(report.exit_code, 1)
        self.assertEqual(target.read_text(), "my changes")
        self.assertEqual((self.root / "one" / "SKILL.md").read_text(), "newer")

    def test_claude_migration_rolls_back_if_state_write_fails(self):
        self.assertEqual(self.run_reconcile()[0].exit_code, 0)
        shutil.rmtree(self.claude_root / "one")
        self.claude_state_file.unlink()
        make_symlink(self.claude_root / "one", self.root / "one")
        # Blocking the atomic temp file forces _save_json to fail with OSError.
        self.claude_state_file.with_suffix(".tmp").mkdir(parents=True)

        report, _, _ = self.run_reconcile()
        self.assertEqual(report.failures, ("one",))
        self.assertTrue((self.claude_root / "one").is_symlink())
        self.assertEqual(
            (self.claude_root / "one").resolve(), (self.root / "one").resolve()
        )

    def test_downloads_once_per_source_with_only_requested_names(self):
        self.set_manifest({"owner/pack": ["one", "two"], "other/pack": ["three"]})
        report, fetch_calls, _ = self.run_reconcile()
        self.assertEqual(report.exit_code, 0)
        self.assertEqual(
            fetch_calls,
            [(["one", "two"], "owner/pack"), (["three"], "other/pack")],
        )

        # Sync fetches only a newly added selection, not its installed siblings.
        self.set_manifest(
            {"owner/pack": ["one", "two", "four"], "other/pack": ["three"]}
        )
        report, fetch_calls, _ = self.run_reconcile()
        self.assertEqual(report.exit_code, 0)
        self.assertEqual(fetch_calls, [(["four"], "owner/pack")])

    def test_unchanged_download_does_not_replace_files_or_rewrite_state(self):
        self.run_reconcile()
        before_state = self.state_file.read_bytes()
        before_mtime = (self.root / "one" / "SKILL.md").stat().st_mtime_ns
        before_state_mtime = self.state_file.stat().st_mtime_ns

        report, _, _ = self.run_reconcile("update")
        self.assertEqual(report.exit_code, 0)
        stdout, stderr = render(report)
        self.assertEqual(
            stdout.splitlines(),
            ["Skills update: 1 selected across .agents and .claude; up to date."],
        )
        self.assertEqual(stderr, "")
        self.assertEqual(
            [(o.destination, o.skill, o.action) for o in report.outcomes],
            [(".agents", "one", "unchanged"), (".claude", "one", "ok")],
        )
        self.assertEqual(
            (self.root / "one" / "SKILL.md").stat().st_mtime_ns, before_mtime
        )
        self.assertEqual(self.state_file.stat().st_mtime_ns, before_state_mtime)
        self.assertEqual(self.state_file.read_bytes(), before_state)

    def test_failed_source_preserves_its_skills_and_other_sources_continue(self):
        self.set_manifest({"owner/pack": ["one", "two"], "other/pack": ["three"]})
        self.run_reconcile()

        def failed_source(names, source, stage):
            if source == "owner/pack":
                raise subprocess.CalledProcessError(1, "skills")
            for name in names:
                self.write_skill(stage / name, "updated")
            return stage

        report, fetch_calls, _ = self.run_reconcile("update", fetch=failed_source)
        self.assertEqual(report.exit_code, 1)
        self.assertEqual(len(fetch_calls), 2)
        self.assertEqual((self.root / "one" / "SKILL.md").read_text(), "original")
        self.assertEqual((self.root / "two" / "SKILL.md").read_text(), "original")
        self.assertEqual((self.root / "three" / "SKILL.md").read_text(), "updated")

    def test_failure_diagnostics_strip_ansi_and_route_to_stderr(self):
        self.set_manifest({"owner/pack": ["one"], "other/pack": ["two"]})

        def failing_fetch(names, source, stage):
            if source == "owner/pack":
                raise subprocess.CalledProcessError(
                    1, "skills", output="\x1b[31mUpstream unavailable\x1b[0m\n"
                )
            return self.default_fetch(names, source, stage)

        report, _, _ = self.run_reconcile(fetch=failing_fetch)
        self.assertEqual(report.exit_code, 1)
        stdout, stderr = render(report)
        self.assertIn(
            "Skills sync: 2 selected across .agents and .claude; 1 incomplete.", stdout
        )
        self.assertIn("installed two", stdout)
        self.assertIn("installed two (.claude)", stdout)
        self.assertNotIn("error", stdout.lower())
        self.assertIn("error remote:owner/pack", stderr)
        self.assertIn("Upstream unavailable", stderr)
        self.assertNotIn("\x1b[", stderr)

    def test_partial_failure_keeps_previous_install_and_installs_other_items(self):
        self.run_reconcile()
        self.set_manifest({"owner/pack": ["one", "two"]})

        def unavailable(names, source, stage):
            for name in names:
                if name != "one":
                    self.write_skill(stage / name)
            return stage

        report, _, _ = self.run_reconcile("update", fetch=unavailable)
        self.assertEqual(report.exit_code, 1)
        self.assertEqual((self.root / "one" / "SKILL.md").read_text(), "original")
        self.assertTrue((self.root / "two" / "SKILL.md").is_file())

    def test_local_edits_and_source_changes_are_preserved(self):
        self.run_reconcile()
        (self.root / "one" / "SKILL.md").write_text("my edits", encoding="utf-8")
        self.assertEqual(self.run_reconcile("update")[0].exit_code, 1)
        self.assertEqual((self.root / "one" / "SKILL.md").read_text(), "my edits")

        (self.root / "one" / "SKILL.md").write_text("original", encoding="utf-8")
        self.set_manifest({"someone/else": ["one"]})
        report, _, _ = self.run_reconcile()
        self.assertEqual(report.exit_code, 1)
        _, stderr = render(report)
        self.assertIn("source changed", stderr)

    def test_missing_owned_copies_reinstall_from_changed_source(self):
        self.assertEqual(self.run_reconcile()[0].exit_code, 0)
        roots = (self.root, self.claude_root)
        states = (self.state_file, self.claude_state_file)
        baselines = [path.read_bytes() for path in states]
        for root in roots:
            shutil.rmtree(root / "one")
        self.write_skill(self.repo / "custom" / "one", "my custom version")
        self.set_manifest({"./custom": ["one"]})

        report, _, _ = self.run_reconcile(dry_run=True)
        self.assertEqual(report.exit_code, 0, render(report))
        self.assertEqual([o.action for o in report.outcomes], ["would_install"] * 2)
        self.assertEqual([path.read_bytes() for path in states], baselines)
        for root in roots:
            self.assertFalse((root / "one").exists())

        report, _, _ = self.run_reconcile()
        self.assertEqual(report.exit_code, 0, render(report))
        for root, state in zip(roots, states, strict=True):
            self.assertEqual(
                (root / "one" / "SKILL.md").read_text(), "my custom version"
            )
            self.assertEqual(
                self.read_json(state)["skills"]["one"]["source"], "local:custom/one"
            )

    def test_custom_source_changes_refresh_but_local_edits_conflict(self):
        custom = self.write_skill(self.repo / "custom" / "mine")
        self.set_manifest({"./custom": ["mine"]})
        self.assertEqual(self.run_reconcile()[0].exit_code, 0)
        (custom / "SKILL.md").write_text("edited in rig", encoding="utf-8")
        self.assertEqual(self.run_reconcile()[0].exit_code, 0)
        self.assertEqual((self.root / "mine" / "SKILL.md").read_text(), "edited in rig")
        (self.root / "mine" / "SKILL.md").write_text("local edit", encoding="utf-8")
        self.assertEqual(self.run_reconcile()[0].exit_code, 1)

    def test_one_local_source_selects_multiple_skills(self):
        self.write_skill(self.repo / "agents" / "skills" / "one")
        self.write_skill(self.repo / "agents" / "skills" / "two")
        self.set_manifest({"./agents/skills": ["one", "two"]})
        report, fetch_calls, _ = self.run_reconcile()
        self.assertEqual(report.exit_code, 0)
        self.assertEqual(fetch_calls, [])
        records = self.read_json(self.state_file)["skills"]
        self.assertEqual(records["one"]["source"], "local:agents/skills/one")
        self.assertEqual(records["two"]["source"], "local:agents/skills/two")
        self.assertTrue((self.root / "one" / "SKILL.md").is_file())
        self.assertTrue((self.root / "two" / "SKILL.md").is_file())

    def test_custom_update_preview_includes_claude_without_writing(self):
        custom = self.write_skill(self.repo / "custom" / "mine")
        self.set_manifest({"./custom": ["mine"]})
        self.assertEqual(self.run_reconcile()[0].exit_code, 0)
        (custom / "SKILL.md").write_text("new custom contents", encoding="utf-8")
        report, fetch_calls, _ = self.run_reconcile(dry_run=True)
        self.assertEqual(report.exit_code, 0)
        stdout, _ = render(report)
        self.assertIn("would update mine", stdout)
        self.assertIn("would update mine (.claude)", stdout)
        self.assertEqual(fetch_calls, [])
        self.assertEqual((self.root / "mine" / "SKILL.md").read_text(), "original")
        self.assertEqual(
            (self.claude_root / "mine" / "SKILL.md").read_text(), "original"
        )

    def test_missing_shared_preview_reports_unmanaged_claude_conflict(self):
        target = self.write_skill(self.claude_root / "one", "independent")
        report, fetch_calls, _ = self.run_reconcile(dry_run=True)
        self.assertEqual(report.exit_code, 1)
        stdout, stderr = render(report)
        self.assertIn("error one (.claude): unmanaged installation", stderr)
        self.assertNotIn("would install one (.claude)", stdout)
        self.assertNotIn("error", stdout.lower())
        self.assertEqual(fetch_calls, [])
        self.assertEqual((target / "SKILL.md").read_text(), "independent")
        self.assertFalse(self.root.exists())

    def test_owned_download_can_be_explicitly_forked_to_identical_custom_source(self):
        self.run_reconcile()
        custom = self.write_skill(self.repo / "custom" / "one")
        self.set_manifest({"./custom": ["one"]})
        self.assertEqual(self.run_reconcile()[0].exit_code, 1)
        before = self.state_file.read_bytes()
        self.assertEqual(
            self.run_reconcile(adopt_existing=True, dry_run=True)[0].exit_code, 0
        )
        self.assertEqual(self.state_file.read_bytes(), before)
        (custom / "SKILL.md").write_text("different source contents", encoding="utf-8")
        self.assertEqual(self.run_reconcile(adopt_existing=True)[0].exit_code, 1)
        self.assertEqual((self.root / "one" / "SKILL.md").read_text(), "original")
        (custom / "SKILL.md").write_text("original", encoding="utf-8")
        self.assertEqual(self.run_reconcile(adopt_existing=True)[0].exit_code, 0)
        self.assertEqual(
            self.read_json(self.state_file)["skills"]["one"]["source"],
            "local:custom/one",
        )
        (custom / "SKILL.md").write_text("my custom version", encoding="utf-8")
        self.assertEqual(self.run_reconcile()[0].exit_code, 0)
        self.assertEqual(
            (self.root / "one" / "SKILL.md").read_text(), "my custom version"
        )

    def test_removal_requires_confirmation_and_preserves_modified_copies(self):
        self.run_reconcile()
        self.set_manifest()
        report, _, confirm_calls = self.run_reconcile(confirm=lambda _: False)
        self.assertEqual(report.exit_code, 1)
        self.assertEqual(len(confirm_calls), 1)
        self.assertTrue((self.root / "one").exists())
        self.assertTrue((self.claude_root / "one").exists())

        report, _, confirm_calls = self.run_reconcile(confirm=lambda _: True)
        self.assertEqual(report.exit_code, 0)
        self.assertEqual(len(confirm_calls), 1)
        self.assertFalse((self.root / "one").exists())
        self.assertFalse((self.claude_root / "one").exists())

    def test_removing_modified_copies_does_not_prompt(self):
        self.run_reconcile()
        (self.root / "one" / "SKILL.md").write_text("modified", encoding="utf-8")
        (self.claude_root / "one" / "SKILL.md").write_text("modified", encoding="utf-8")
        self.set_manifest()
        report, _, confirm_calls = self.run_reconcile(confirm=lambda _: True)
        self.assertEqual(report.exit_code, 1)
        self.assertEqual(confirm_calls, [])
        self.assertEqual((self.root / "one" / "SKILL.md").read_text(), "modified")
        self.assertEqual(
            (self.claude_root / "one" / "SKILL.md").read_text(), "modified"
        )

    def test_adoption_requires_explicit_trust_and_matching_source(self):
        self.write_skill(self.root / "one")
        self.write_json(
            self.home / ".agents" / ".skill-lock.json",
            {"skills": {"one": {"source": "owner/pack"}}},
        )
        self.assertEqual(self.run_reconcile()[0].exit_code, 1)
        self.assertEqual(self.run_reconcile(adopt_existing=True)[0].exit_code, 0)
        self.assertIn("one", self.read_json(self.state_file)["skills"])

    def test_unmanaged_collision_without_metadata_is_preserved(self):
        self.write_skill(self.root / "one", "unknown origin")
        self.assertEqual(self.run_reconcile(adopt_existing=True)[0].exit_code, 1)
        self.assertEqual((self.root / "one" / "SKILL.md").read_text(), "unknown origin")

    def test_dry_run_does_not_download_create_state_or_remove(self):
        report, fetch_calls, confirm_calls = self.run_reconcile(dry_run=True)
        self.assertEqual(report.exit_code, 0)
        stdout, _ = render(report)
        self.assertIn("Skills sync plan:", stdout)
        self.assertIn("would install one", stdout)
        self.assertIn("would install one (.claude)", stdout)
        self.assertEqual(fetch_calls, [])
        self.assertEqual(confirm_calls, [])
        self.assertFalse(self.home.exists())

    def test_missing_manifest_raises_skills_error(self):
        self.manifest.unlink()
        with self.assertRaisesRegex(skills.SkillsError, "skill selection manifest"):
            self.run_reconcile()

    def test_duplicate_names_and_escaping_custom_paths_rejected(self):
        self.set_manifest({"a/b": ["one"], "c/d": ["ONE"]})
        with self.assertRaises(skills.SkillsError):
            self.run_reconcile()

        self.set_manifest({"./../escape": ["one"]})
        with self.assertRaises(skills.SkillsError):
            self.run_reconcile()

    def test_state_version_must_be_integer_one(self):
        for version in (True, 1.0):
            self.write_json(self.state_file, {"version": version, "skills": {}})
            with self.assertRaisesRegex(skills.SkillsError, "invalid local state"):
                self.run_reconcile()

    def test_malformed_legacy_skill_lock_raises_skills_error(self):
        for payload in ({"skills": ["not-a-dict"]}, {"version": 1}):
            self.write_json(self.home / ".agents" / ".skill-lock.json", payload)
            with self.assertRaisesRegex(
                skills.SkillsError, "invalid legacy skill lock"
            ):
                self.run_reconcile()

    def test_update_rolls_back_when_state_write_fails(self):
        self.run_reconcile()
        before = self.read_json(self.state_file)
        self.state_file.with_suffix(".tmp").mkdir(parents=True)

        def replacement(names, source, stage):
            for name in names:
                self.write_skill(stage / name, "replacement")
            return stage

        report, _, _ = self.run_reconcile("update", fetch=replacement)
        self.assertEqual(report.exit_code, 1)
        self.assertEqual((self.root / "one" / "SKILL.md").read_text(), "original")
        self.assertEqual(before, self.read_json(self.state_file))

    def test_fetcher_omitting_requested_skill_is_rejected(self):
        def empty_fetch(names, source, stage):
            return stage / ".agents" / "skills"

        report, _, _ = self.run_reconcile(fetch=empty_fetch)
        self.assertEqual(report.exit_code, 1)
        self.assertFalse((self.root / "one").exists())

    def test_edit_during_download_is_preserved(self):
        self.run_reconcile()

        def concurrent_edit(names, source, stage):
            for name in names:
                (self.root / name / "SKILL.md").write_text(
                    "edited during fetch", encoding="utf-8"
                )
                self.write_skill(stage / name, "downloaded")
            return stage

        report, _, _ = self.run_reconcile("update", fetch=concurrent_edit)
        self.assertEqual(report.exit_code, 1)
        _, stderr = render(report)
        self.assertIn("changed during download", stderr)
        self.assertEqual(
            (self.root / "one" / "SKILL.md").read_text(), "edited during fetch"
        )

    def test_batched_removal_covers_multiple_skills_across_both_destinations(self):
        self.set_manifest({"owner/pack": ["one", "two"]})
        self.assertEqual(self.run_reconcile()[0].exit_code, 0)
        self.set_manifest()

        dry_report, _, dry_confirms = self.run_reconcile(
            dry_run=True, confirm=lambda _: True
        )
        self.assertEqual(dry_report.exit_code, 0)
        self.assertEqual(dry_confirms, [])
        self.assertEqual(
            [
                (o.destination, o.skill)
                for o in dry_report.outcomes
                if o.action == "remove_pending"
            ],
            [
                (".agents", "one"),
                (".agents", "two"),
                (".claude", "one"),
                (".claude", "two"),
            ],
        )

        report, _, confirm_calls = self.run_reconcile(confirm=lambda _: True)
        self.assertEqual(report.exit_code, 0)
        self.assertEqual(len(confirm_calls), 1)
        self.assertEqual(
            [(item.destination, item.skill) for item in confirm_calls[0]],
            [
                (".agents", "one"),
                (".agents", "two"),
                (".claude", "one"),
                (".claude", "two"),
            ],
        )
        for name in ("one", "two"):
            self.assertFalse((self.root / name).exists())
            self.assertFalse((self.claude_root / name).exists())

    def test_removal_rechecks_digest_after_confirmation(self):
        self.run_reconcile()
        self.set_manifest()

        def edit_during_prompt(_removals):
            (self.root / "one" / "SKILL.md").write_text(
                "edited during prompt", encoding="utf-8"
            )
            return True

        report, _, confirm_calls = self.run_reconcile(confirm=edit_during_prompt)
        self.assertEqual(len(confirm_calls), 1)
        self.assertEqual(report.exit_code, 1)
        self.assertEqual(
            (self.root / "one" / "SKILL.md").read_text(), "edited during prompt"
        )
        _, stderr = render(report)
        self.assertIn("changed during confirmation", stderr)

    def test_partial_modification_excludes_modified_destination_from_removal_batch(
        self,
    ):
        self.run_reconcile()
        (self.root / "one" / "SKILL.md").write_text("local edit", encoding="utf-8")
        self.set_manifest()

        report, _, confirm_calls = self.run_reconcile(confirm=lambda _: True)
        self.assertEqual(report.exit_code, 1)
        self.assertEqual(len(confirm_calls), 1)
        self.assertEqual(
            [(item.destination, item.skill) for item in confirm_calls[0]],
            [(".claude", "one")],
        )
        self.assertEqual((self.root / "one" / "SKILL.md").read_text(), "local edit")
        self.assertFalse((self.claude_root / "one").exists())

    def test_broken_symlink_at_skills_root_rejected_for_both_destinations(self):
        for root in (self.root, self.claude_root):
            with self.subTest(root=root):
                if self.home.exists():
                    shutil.rmtree(self.home)
                root.parent.mkdir(parents=True, exist_ok=True)
                make_symlink(root, self.base / "missing-target")
                with self.assertRaisesRegex(
                    skills.SkillsError, "linked .* skills root"
                ):
                    self.run_reconcile()

    def test_broken_windows_junction_at_skills_root_rejected_for_both_destinations(
        self,
    ):
        for root in (self.root, self.claude_root):
            with self.subTest(root=root):
                if self.home.exists():
                    shutil.rmtree(self.home)
                target = self.base / f"gone-{root.parent.name}"
                target.mkdir()
                root.parent.mkdir(parents=True, exist_ok=True)
                make_junction(root, target)
                target.rmdir()
                with self.assertRaisesRegex(
                    skills.SkillsError, "linked .* skills root"
                ):
                    self.run_reconcile()

    def test_broken_windows_junction_on_skill_detected_identically_in_both_destinations(
        self,
    ):
        for dest_name, root in (
            (".agents", self.root),
            (".claude", self.claude_root),
        ):
            with self.subTest(destination=dest_name):
                if self.home.exists():
                    shutil.rmtree(self.home)
                root.mkdir(parents=True, exist_ok=True)
                target = self.base / f"gone-skill-{dest_name.lstrip('.')}"
                target.mkdir()
                skill_link = root / "one"
                make_junction(skill_link, target)
                target.rmdir()

                report, _, _ = self.run_reconcile()
                self.assertEqual(report.exit_code, 1)
                self.assertIn("one", report.failures)
                self.assertTrue(skill_link.is_junction())
                matching_errors = [
                    o
                    for o in report.outcomes
                    if o.destination == dest_name
                    and o.skill == "one"
                    and o.action == "error"
                    and o.detail is not None
                    and "not an ordinary skill directory" in o.detail
                ]
                self.assertEqual(len(matching_errors), 1)

    def test_broken_windows_junction_on_removed_skill_is_reported_not_pruned(self):
        self.assertEqual(self.run_reconcile()[0].exit_code, 0)
        for dest_name, root in (
            (".agents", self.root),
            (".claude", self.claude_root),
        ):
            shutil.rmtree(root / "one")
            target = self.base / f"gone-removed-{dest_name.lstrip('.')}"
            target.mkdir()
            make_junction(root / "one", target)
            target.rmdir()

        self.set_manifest()
        report, _, confirm_calls = self.run_reconcile(confirm=lambda _: True)
        self.assertEqual(report.exit_code, 1)
        self.assertEqual(confirm_calls, [])
        self.assertTrue((self.root / "one").is_junction())
        self.assertTrue((self.claude_root / "one").is_junction())
        error_dests = {
            o.destination
            for o in report.outcomes
            if o.skill == "one"
            and o.action == "error"
            and o.detail is not None
            and "not an ordinary skill directory" in o.detail
        }
        self.assertEqual(error_dests, {".agents", ".claude"})

    def test_root_replaced_with_junction_during_confirmation_is_preserved(self):
        self.assertEqual(self.run_reconcile()[0].exit_code, 0)
        outside = self.base / "outside-skills"
        self.write_skill(outside / "one", "original")
        self.set_manifest()

        def swap_root_during_prompt(_removals):
            shutil.rmtree(self.root)
            make_junction(self.root, outside)
            return True

        report, _, confirm_calls = self.run_reconcile(confirm=swap_root_during_prompt)
        self.assertEqual(len(confirm_calls), 1)
        self.assertEqual(report.exit_code, 1)
        self.assertTrue((outside / "one" / "SKILL.md").is_file())
        _, stderr = render(report)
        self.assertIn("changed during confirmation", stderr)

    def test_default_confirm_preserves_pending_removals_and_exits_nonzero(self):
        self.assertEqual(self.run_reconcile()[0].exit_code, 0)
        self.set_manifest()
        report = skills.sync(self.repo, self.home, fetcher=self.default_fetch)
        self.assertEqual(report.exit_code, 1)
        stdout, _ = render(report)
        self.assertIn("pending removal one", stdout)
        self.assertIn("pending removal one (.claude)", stdout)
        self.assertTrue((self.root / "one").is_dir())
        self.assertTrue((self.claude_root / "one").is_dir())

    def test_non_dry_run_reports_adopted_and_removed_mutations(self):
        self.write_skill(self.root / "one")
        self.write_skill(self.claude_root / "one")
        self.write_json(
            self.home / ".agents" / ".skill-lock.json",
            {"skills": {"one": {"source": "owner/pack"}}},
        )

        adopted_report, _, _ = self.run_reconcile(adopt_existing=True)
        self.assertEqual(adopted_report.exit_code, 0)
        adopted_stdout, _ = render(adopted_report)
        self.assertIn("adopted one", adopted_stdout)
        self.assertIn("adopted one (.claude)", adopted_stdout)

        self.set_manifest()
        removed_report, _, _ = self.run_reconcile(confirm=lambda _: True)
        self.assertEqual(removed_report.exit_code, 0)
        removed_stdout, _ = render(removed_report)
        self.assertIn("removed one", removed_stdout)
        self.assertIn("removed one (.claude)", removed_stdout)

    def test_non_dry_run_reports_migrated_mutation(self):
        self.write_skill(self.root / "one")
        self.write_json(
            self.home / ".agents" / ".skill-lock.json",
            {"skills": {"one": {"source": "owner/pack"}}},
        )
        self.claude_root.mkdir(parents=True, exist_ok=True)
        make_symlink(self.claude_root / "one", self.root / "one")

        report, _, _ = self.run_reconcile(adopt_existing=True)
        self.assertEqual(report.exit_code, 0)
        stdout, _ = render(report)
        self.assertIn("migrated one (.claude)", stdout)

    def test_update_dry_run_distinguishes_outdated_from_current_without_writing(self):
        self.set_manifest({"owner/pack": ["one", "two"]})
        self.assertEqual(self.run_reconcile()[0].exit_code, 0)
        before_state = self.state_file.read_bytes()
        before_claude_state = self.claude_state_file.read_bytes()

        def mixed_upstream(names, source, stage):
            root = stage / ".agents" / "skills"
            for name in names:
                content = "updated" if name == "one" else "original"
                self.write_skill(root / name, content)
            return root

        report, fetch_calls, _ = self.run_reconcile(
            "update", dry_run=True, fetch=mixed_upstream
        )
        self.assertEqual(report.exit_code, 0)
        self.assertEqual(fetch_calls, [(["one", "two"], "owner/pack")])
        stdout, stderr = render(report)
        self.assertEqual(stderr, "")
        self.assertIn("would update one", stdout)
        self.assertIn("would update one (.claude)", stdout)
        self.assertNotIn("two", stdout)
        self.assertEqual((self.root / "one" / "SKILL.md").read_text(), "original")
        self.assertEqual(
            (self.claude_root / "one" / "SKILL.md").read_text(), "original"
        )
        self.assertEqual(self.state_file.read_bytes(), before_state)
        self.assertEqual(self.claude_state_file.read_bytes(), before_claude_state)

    def test_update_dry_run_marks_unverified_skills_when_upstream_check_fails(self):
        self.set_manifest({"owner/pack": ["one"], "other/pack": ["two"]})
        self.assertEqual(self.run_reconcile()[0].exit_code, 0)

        def flaky_upstream(names, source, stage):
            if source == "owner/pack":
                raise subprocess.CalledProcessError(1, "skills", output="offline\n")
            return self.stage_skills(names, stage, "updated")

        report, _, _ = self.run_reconcile("update", dry_run=True, fetch=flaky_upstream)
        self.assertEqual(report.exit_code, 1)
        self.assertEqual(report.failures, ("one",))
        stdout, stderr = render(report)
        self.assertIn("unverified one (upstream check failed)", stdout)
        self.assertIn("unverified one (.claude) (upstream check failed)", stdout)
        self.assertNotIn("exited with status", stdout)
        self.assertNotIn("would update one", stdout)
        self.assertIn("would update two", stdout)
        self.assertIn("would update two (.claude)", stdout)
        self.assertIn("error remote:owner/pack", stderr)
        self.assertIn("offline", stderr)
        self.assertEqual((self.root / "two" / "SKILL.md").read_text(), "original")

    def test_update_dry_run_fails_when_custom_source_is_missing(self):
        self.set_manifest({"./custom": ["missing"]})
        report, _, _ = self.run_reconcile("update", dry_run=True)
        self.assertEqual(report.exit_code, 1)
        stdout, stderr = render(report)
        self.assertNotIn("would install", stdout)
        self.assertNotIn("would update", stdout)
        self.assertIn("error missing", stderr)

    def test_update_filters_to_named_skills_without_touching_others_or_proposing_removals(
        self,
    ):
        self.set_manifest({"owner/pack": ["one", "two"], "other/pack": ["three"]})
        self.assertEqual(self.run_reconcile()[0].exit_code, 0)
        # Unselect "three" and seed an unrelated legacy link entry to prove targeted
        # updates neither remove unselected skills nor prune unrelated link state.
        self.set_manifest({"owner/pack": ["one", "two"]})
        legacy_links = self.home / ".local" / "state" / "rig" / "claude-links.json"
        self.write_json(legacy_links, {"version": 1, "links": ["unrelated"]})

        report, fetch_calls, confirm_calls = self.run_reconcile(
            "update",
            fetch=lambda names, _source, stage: self.stage_skills(
                names, stage, "updated"
            ),
            confirm=lambda _: True,
            only=["one"],
        )
        self.assertEqual(report.exit_code, 0)
        self.assertEqual(report.selected, ("one",))
        self.assertEqual(fetch_calls, [(["one"], "owner/pack")])
        self.assertEqual(confirm_calls, [])
        self.assertEqual(self.read_json(legacy_links)["links"], ["unrelated"])
        self.assertEqual((self.root / "one" / "SKILL.md").read_text(), "updated")
        self.assertEqual((self.claude_root / "one" / "SKILL.md").read_text(), "updated")
        self.assertEqual((self.root / "two" / "SKILL.md").read_text(), "original")
        self.assertEqual(
            (self.claude_root / "two" / "SKILL.md").read_text(), "original"
        )
        self.assertEqual((self.root / "three" / "SKILL.md").read_text(), "original")
        self.assertEqual(
            (self.claude_root / "three" / "SKILL.md").read_text(), "original"
        )

    def test_update_rejects_unknown_or_unselected_skill_names(self):
        self.assertEqual(self.run_reconcile()[0].exit_code, 0)
        self.write_skill(self.root / "unlisted")

        with self.assertRaisesRegex(
            skills.SkillsError, "unknown or unselected skills: missing, unlisted"
        ):
            self.run_reconcile("update", only=["one", "missing", "unlisted"])

    def test_concurrent_writer_lock_is_preserved_and_dry_run_ignores_it(self):
        lock = self.state_file.with_suffix(".lock")
        lock.parent.mkdir(parents=True)
        lock.write_text("another process", encoding="utf-8")

        with self.assertRaisesRegex(skills.SkillsError, "stale lock"):
            self.run_reconcile()
        self.assertEqual(lock.read_text(), "another process")
        self.assertFalse(self.root.exists())

        dry_report, _, _ = self.run_reconcile(dry_run=True)
        self.assertEqual(dry_report.exit_code, 0)
        self.assertEqual(lock.read_text(), "another process")


if __name__ == "__main__":
    unittest.main()
