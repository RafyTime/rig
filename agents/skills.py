# /// script
# requires-python = ">=3.12"
# dependencies = []
# ///
"""Reconcile selected global skills; downloads are staged through Vercel's CLI."""

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, TypedDict

REPO = Path(__file__).resolve().parent.parent
SKILLS_CLI = "skills@latest"

Command = Literal["sync", "update"]
Action = Literal[
    "ok",
    "unchanged",
    "installed",
    "updated",
    "adopted",
    "migrated",
    "removed",
    "would_install",
    "would_update",
    "would_adopt",
    "would_migrate",
    "unverified",
    "remove_pending",
    "error",
]


class Ownership(TypedDict):
    source: str
    digest: str


class OwnershipState(TypedDict):
    version: Literal[1]
    skills: dict[str, Ownership]


class LinkState(TypedDict):
    version: Literal[1]
    links: list[str]


class Selection(TypedDict):
    source: str
    local: Path | None


@dataclass(frozen=True)
class SkillOutcome:
    destination: str
    skill: str
    action: Action
    detail: str | None = None
    diagnostics: str | None = None


@dataclass(frozen=True)
class PendingRemoval:
    destination: str
    skill: str
    target: Path


@dataclass(frozen=True)
class ReconcileReport:
    command: Command
    dry_run: bool
    selected: tuple[str, ...]
    outcomes: tuple[SkillOutcome, ...]
    failures: tuple[str, ...]

    @property
    def exit_code(self) -> int:
        return int(bool(self.failures))


@dataclass(frozen=True)
class FormattedReport:
    stdout: tuple[str, ...]
    stderr: tuple[str, ...]


@dataclass(frozen=True)
class Destination:
    name: str
    root: Path
    state_file: Path
    state_label: str
    candidate_root: Path | None = None
    legacy_lock_file: Path | None = None
    legacy_links_file: Path | None = None
    migrate_links: bool = False
    require_shared_success: bool = False


@dataclass(frozen=True)
class ActionPair:
    planned: Action
    completed: Action


@dataclass(frozen=True)
class _RemovalPlan:
    item: PendingRemoval
    destination: Destination
    state: OwnershipState
    expected_digest: str | None
    expected_link: Path | None


@dataclass(frozen=True)
class _PendingFetch:
    name: str
    installed_digest: str | None


@dataclass
class _RunContext:
    outcomes: list[SkillOutcome]
    failures: list[str]
    pending_removals: list[_RemovalPlan]
    staged_digests: dict[str, str]
    unverified: set[str]

    def record_error(self, destination: str, label: str, error: Exception) -> None:
        reason, diagnostics = format_error(error)
        self.outcomes.append(
            SkillOutcome(
                destination,
                label,
                "error",
                detail=reason,
                diagnostics=diagnostics,
            )
        )

    def record_unverified(self, destination: str, name: str) -> None:
        self.unverified.add(name)
        self.outcomes.append(
            SkillOutcome(
                destination,
                name,
                "unverified",
                detail="upstream check failed",
            )
        )


@dataclass(frozen=True)
class _DestinationState:
    destination: Destination
    state: OwnershipState
    legacy_links: LinkState | None


Fetcher = Callable[[list[str], str, Path], Path]
Confirm = Callable[[Sequence[PendingRemoval]], bool]


def valid_name(name):
    return isinstance(name, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", name)


def version_1(value) -> bool:
    # JSON true and 1.0 compare equal to 1 but are not schema version 1.
    return type(value) is int and value == 1


def read_json(path: Path) -> Any:
    # Untrusted JSON; callers validate before narrowing to a typed shape.
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def load_ownership(path: Path, label: str) -> OwnershipState:
    """Read an ownership state file; a missing or empty file owns nothing."""
    state = read_json(path)
    if not state:
        return {"version": 1, "skills": {}}
    if not version_1(state.get("version")) or not isinstance(state.get("skills"), dict):
        raise ValueError(f"invalid {label}: {path}")
    if any(
        not valid_name(name)
        or not isinstance(record, dict)
        or not isinstance(record.get("source"), str)
        or not isinstance(record.get("digest"), str)
        for name, record in state["skills"].items()
    ):
        raise ValueError(f"invalid ownership entries: {path}")
    return state


def save_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def linked(path: Path) -> bool:
    return path.is_symlink() or path.is_junction()


def exists_or_linked(path: Path) -> bool:
    return path.exists() or linked(path)


def matches_link(link: Path, source: Path) -> bool:
    return link.is_symlink() and link.resolve() == source.resolve()


def digest(path):
    """Hash relative paths, file contents, and executable bits; reject links."""
    if linked(path) or not path.is_dir():
        raise ValueError(f"not an ordinary skill directory: {path}")
    result = hashlib.sha256()
    for entry in sorted(path.rglob("*")):
        if linked(entry):
            raise ValueError(f"linked content needs manual attention: {entry}")
        if entry.is_file():
            result.update(entry.relative_to(path).as_posix().encode() + b"\0")
            result.update(entry.read_bytes() + b"\0")
            # Windows does not preserve POSIX executable bits.
            if os.name != "nt":
                result.update(str(entry.stat().st_mode & 0o111).encode())
    if not (path / "SKILL.md").is_file():
        raise ValueError(f"missing SKILL.md: {path}")
    return result.hexdigest()


def selections(manifest, repo):
    if not isinstance(manifest, dict) or not version_1(manifest.get("version")):
        raise ValueError("expected manifest version 1")
    if not isinstance(manifest.get("sources"), list) or "custom" in manifest:
        raise TypeError("use one sources list with source and skills entries")
    result = {}
    folded = set()

    def add(name, source, local=None):
        if not valid_name(name):
            raise ValueError(f"invalid skill directory name: {name!r}")
        if name.casefold() in folded:
            raise ValueError(f"duplicate skill name: {name}")
        folded.add(name.casefold())
        result[name] = {"source": source, "local": local}

    for entry in manifest["sources"]:
        if not isinstance(entry, dict):
            raise TypeError("each source entry must be an object")
        source, names = entry.get("source"), entry.get("skills")
        if (
            not isinstance(source, str)
            or not source
            or source.startswith("-")
            or not isinstance(names, list)
        ):
            raise ValueError(f"invalid source selection: {source!r}")
        container = None
        if source.startswith("./"):
            container = (repo / source).resolve()
            if not container.is_relative_to(repo.resolve()):
                raise ValueError(f"local source must be inside rig: {source}")
        for name in names:
            if container is None:
                add(name, "remote:" + source)
            else:
                if not valid_name(name):
                    raise ValueError(f"invalid skill directory name: {name!r}")
                local = (container / name).resolve()
                if not local.is_relative_to(container):
                    raise ValueError(f"skill must be inside its local source: {name}")
                relative = local.relative_to(repo.resolve()).as_posix()
                add(name, "local:" + relative, local)
    return result


def download(names, source, staging):
    """Project scope confines CLI file writes to staging, not the global setup."""
    executable = shutil.which("bunx")
    if not executable:
        raise ValueError("bunx is required to download skills; install Bun")
    subprocess.run(
        [
            executable,
            SKILLS_CLI,
            "add",
            source,
            "--skill",
            *names,
            "--agent",
            "codex",
            "--yes",
            "--copy",
        ],
        cwd=staging,
        check=True,
        timeout=300,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    return staging / ".agents" / "skills"


def publish(
    candidate,
    target,
    state: OwnershipState,
    record: Ownership,
    state_file,
    expected_link=None,
):
    """Replace one skill and its baseline together; roll back on ordinary errors."""
    with tempfile.TemporaryDirectory(prefix=".rig-", dir=target.parent) as work:
        work = Path(work)
        incoming, backup = work / "new", work / "old"
        shutil.copytree(candidate, incoming)
        old_record = state["skills"].get(target.name)
        had_target = exists_or_linked(target)
        migrating = expected_link is not None and matches_link(target, expected_link)
        if (linked(target) and not migrating) or (
            had_target
            and not migrating
            and (old_record is None or digest(target) != old_record["digest"])
        ):
            raise ValueError("installation changed during download; preserved")
        if had_target:
            target.rename(backup)
        try:
            incoming.rename(target)
            state["skills"][target.name] = record
            save_json(state_file, state)
        except BaseException:
            if target.exists():
                shutil.rmtree(target)
            if had_target:
                backup.rename(target)
            if old_record is None:
                state["skills"].pop(target.name, None)
            else:
                state["skills"][target.name] = old_record
            raise
        if migrating:
            backup.unlink()


def load_legacy_links(path: Path) -> LinkState:
    legacy: LinkState = read_json(path) or {"version": 1, "links": []}
    if (
        not version_1(legacy.get("version"))
        or not isinstance(legacy.get("links"), list)
        or any(not valid_name(name) for name in legacy["links"])
    ):
        raise ValueError(f"invalid Claude link state: {path}")
    return legacy


def format_error(error: Exception) -> tuple[str, str | None]:
    if isinstance(error, subprocess.CalledProcessError):
        reason = f"skills CLI exited with status {error.returncode}"
    elif isinstance(error, subprocess.TimeoutExpired):
        reason = f"skills CLI timed out after {error.timeout} seconds"
    else:
        reason = str(error)
    details = getattr(error, "stdout", None)
    if isinstance(details, bytes):
        details = details.decode("utf-8", errors="replace")
    diagnostics = None
    if isinstance(details, str) and details.strip():
        # Strip terminal cursor/color sequences from captured CLI diagnostics.
        diagnostics = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", details).strip()
    return reason, diagnostics


def confirm_removals(removals: Sequence[PendingRemoval]) -> bool:
    if not sys.stdin.isatty():
        return False
    by_skill: dict[str, list[str]] = {}
    for item in removals:
        by_skill.setdefault(item.skill, []).append(item.destination)
    summary = ", ".join(
        f"{name} ({', '.join(dests)})" for name, dests in sorted(by_skill.items())
    )
    print(f"\n⚠️ Remove managed skills: {summary}", flush=True)
    try:
        return input("⚠️ Remove these managed skills? [y/N] ").strip().lower() == "y"
    except EOFError:
        return False


def planned_actions(*, migrating: bool, installed_digest: str | None) -> ActionPair:
    if migrating:
        return ActionPair("would_migrate", "migrated")
    if installed_digest is None:
        return ActionPair("would_install", "installed")
    return ActionPair("would_update", "updated")


def _check_safe_root(dest: Destination) -> None:
    if linked(dest.root) or (dest.root.exists() and any(dest.root.glob(".rig-*"))):
        raise ValueError(
            f"linked {dest.name} skills root or interrupted operation in {dest.root}; "
            "inspect before retrying"
        )


def _resolve_candidate(
    dest: Destination, name: str, local: Path | None, *, dry_run: bool
) -> Path | None:
    if dest.candidate_root is not None:
        if dry_run and local is not None:
            return local
        return dest.candidate_root / name
    return local


def reconcile_destination(
    dest: Destination,
    *,
    command: Command,
    selected: dict[str, Selection],
    fetcher: Fetcher,
    dry_run: bool,
    adopt_existing: bool,
    upstream_failures: set[str],
    ctx: _RunContext,
    check_removals: bool = True,
) -> _DestinationState:
    state = load_ownership(dest.state_file, dest.state_label)
    records = state["skills"]
    legacy_lock = (
        read_json(dest.legacy_lock_file).get("skills", {})
        if dest.legacy_lock_file is not None
        else {}
    )
    legacy_links = (
        load_legacy_links(dest.legacy_links_file)
        if dest.legacy_links_file is not None
        else None
    )

    _check_safe_root(dest)

    pending_fetches: dict[str, list[_PendingFetch]] = {}

    for name in sorted(selected):
        selection = selected[name]
        source, local = selection["source"], selection["local"]
        target = dest.root / name
        previous = records.get(name)
        try:
            expected_link = (
                dest.candidate_root / name
                if dest.migrate_links and dest.candidate_root is not None
                else None
            )
            migrating = expected_link is not None and matches_link(
                target, expected_link
            )
            installed_digest = (
                None if migrating or not exists_or_linked(target) else digest(target)
            )
            if (
                previous
                and installed_digest is not None
                and installed_digest != previous["digest"]
            ):
                raise ValueError(
                    "local edits detected; preserve or move to a custom skill"
                )
            if dest.require_shared_success and name in upstream_failures:
                if dry_run and name in ctx.unverified:
                    ctx.record_unverified(dest.name, name)
                    continue
                raise ValueError("shared skill reconciliation failed")

            candidate = _resolve_candidate(dest, name, local, dry_run=dry_run)
            staged_digest = (
                ctx.staged_digests.get(name)
                if dry_run and dest.candidate_root is not None
                else None
            )
            # Only mirror destinations may defer to a shared remote install on dry runs;
            # local custom sources must already be readable.
            defer_candidate = (
                dry_run
                and dest.candidate_root is not None
                and local is None
                and staged_digest is None
            )
            candidate_ready = staged_digest is not None or (
                candidate is not None
                and (not defer_candidate or (candidate / "SKILL.md").is_file())
            )
            wanted = (
                staged_digest
                if staged_digest is not None
                else digest(candidate)
                if candidate is not None and candidate_ready
                else None
            )

            if previous and previous["source"] != source:
                can_transfer = (
                    adopt_existing
                    and local is not None
                    and installed_digest == previous["digest"]
                    and wanted is not None
                    and installed_digest == wanted
                )
                if not can_transfer:
                    raise ValueError(
                        "source changed; resolve ownership before replacing"
                    )
                # An explicit, identical local fork can take over an owned copy.
                previous = None

            if installed_digest is not None and not previous:
                if not adopt_existing:
                    raise ValueError(
                        "unmanaged installation; adoption requires matching source and --adopt-existing"
                    )
                if candidate is not None and not candidate_ready:
                    ctx.outcomes.append(
                        SkillOutcome(
                            dest.name,
                            name,
                            "would_adopt",
                            detail="if downloaded contents match",
                        )
                    )
                    continue
                same_legacy_source = (
                    dest.legacy_lock_file is not None
                    and legacy_lock.get(name, {}).get("source")
                    == source.removeprefix("remote:")
                )
                same_candidate = wanted is not None and wanted == installed_digest
                if not (same_legacy_source or same_candidate):
                    raise ValueError(
                        "unmanaged installation; adoption requires matching source and --adopt-existing"
                    )
                if not dry_run:
                    records[name] = {"source": source, "digest": installed_digest}
                    save_json(dest.state_file, state)
                ctx.outcomes.append(
                    SkillOutcome(
                        dest.name,
                        name,
                        "would_adopt" if dry_run else "adopted",
                    )
                )
                if wanted is not None and installed_digest == wanted:
                    continue

            actions = planned_actions(
                migrating=migrating, installed_digest=installed_digest
            )
            if candidate is not None and not candidate_ready:
                ctx.outcomes.append(
                    SkillOutcome(
                        dest.name,
                        name,
                        actions.planned,
                        detail="if shared install succeeds",
                    )
                )
                continue

            if wanted is not None and installed_digest == wanted:
                ctx.outcomes.append(SkillOutcome(dest.name, name, "ok"))
                continue

            refresh = (
                installed_digest is None or candidate is not None or command == "update"
            )
            if not refresh:
                ctx.outcomes.append(SkillOutcome(dest.name, name, "ok"))
                continue

            if dry_run and (candidate is not None or command != "update"):
                ctx.outcomes.append(SkillOutcome(dest.name, name, actions.planned))
                continue

            if candidate is not None:
                assert wanted is not None
                dest.root.mkdir(parents=True, exist_ok=True)
                record: Ownership = {"source": source, "digest": wanted}
                publish(
                    candidate,
                    target,
                    state,
                    record,
                    dest.state_file,
                    expected_link=expected_link if migrating else None,
                )
                ctx.outcomes.append(SkillOutcome(dest.name, name, actions.completed))
            else:
                pending_fetches.setdefault(source, []).append(
                    _PendingFetch(name, installed_digest)
                )
        except (ValueError, OSError, subprocess.SubprocessError) as error:
            ctx.failures.append(name)
            ctx.record_error(dest.name, name, error)

    for source, items in pending_fetches.items():
        try:
            with tempfile.TemporaryDirectory(prefix="rig-fetch-") as staging:
                downloaded = fetcher(
                    [item.name for item in items],
                    source.removeprefix("remote:"),
                    Path(staging),
                )
                for item in items:
                    try:
                        if linked(dest.root):
                            raise ValueError(
                                "installation changed during download; preserved"
                            )
                        target = dest.root / item.name
                        candidate = downloaded / item.name
                        # Verify each request: the CLI may silently skip missing names.
                        wanted = digest(candidate)
                        ctx.staged_digests[item.name] = wanted
                        actual = digest(target) if exists_or_linked(target) else None
                        if actual != item.installed_digest:
                            raise ValueError(
                                "installation changed during download; preserved"
                            )
                        if wanted == item.installed_digest:
                            ctx.outcomes.append(
                                SkillOutcome(dest.name, item.name, "unchanged")
                            )
                            continue
                        actions = planned_actions(
                            migrating=False, installed_digest=item.installed_digest
                        )
                        if dry_run:
                            ctx.outcomes.append(
                                SkillOutcome(dest.name, item.name, actions.planned)
                            )
                            continue
                        dest.root.mkdir(parents=True, exist_ok=True)
                        record = {"source": source, "digest": wanted}
                        publish(candidate, target, state, record, dest.state_file)
                        ctx.outcomes.append(
                            SkillOutcome(dest.name, item.name, actions.completed)
                        )
                    except (ValueError, OSError) as error:
                        ctx.failures.append(item.name)
                        ctx.record_error(dest.name, item.name, error)
                        if dry_run:
                            ctx.record_unverified(dest.name, item.name)
        except (ValueError, OSError, subprocess.SubprocessError) as error:
            ctx.failures.extend(item.name for item in items)
            ctx.record_error(dest.name, source, error)
            if dry_run:
                for item in items:
                    ctx.record_unverified(dest.name, item.name)

    if check_removals:
        legacy_link_names = set(legacy_links["links"]) if legacy_links else set()
        for name in sorted((set(records) | legacy_link_names) - set(selected)):
            target = dest.root / name
            try:
                if not exists_or_linked(target):
                    if not dry_run and name in records:
                        del records[name]
                        save_json(dest.state_file, state)
                    continue
                expected_link = (
                    dest.candidate_root / name
                    if dest.migrate_links
                    and dest.candidate_root is not None
                    and name in legacy_link_names
                    and matches_link(target, dest.candidate_root / name)
                    else None
                )
                if expected_link is None:
                    if name not in records or digest(target) != records[name]["digest"]:
                        raise ValueError("local edits detected; removal preserved")
                    expected_digest = records[name]["digest"]
                else:
                    expected_digest = None
                ctx.pending_removals.append(
                    _RemovalPlan(
                        item=PendingRemoval(dest.name, name, target),
                        destination=dest,
                        state=state,
                        expected_digest=expected_digest,
                        expected_link=expected_link,
                    )
                )
            except (OSError, ValueError) as error:
                ctx.failures.append(name)
                ctx.record_error(dest.name, name, error)

    return _DestinationState(dest, state, legacy_links)


def reconcile(
    command: Command,
    manifest: Path | None = None,
    home: Path | None = None,
    repo: Path | None = None,
    fetcher: Fetcher = download,
    confirm: Confirm | None = None,
    dry_run: bool = False,
    adopt_existing: bool = False,
    only: Sequence[str] | None = None,
) -> ReconcileReport:
    repo_path = REPO if repo is None else repo
    manifest_path = (
        repo_path / "agents" / "skills.json" if manifest is None else manifest
    )
    home_path = Path.home() if home is None else home
    confirm_fn = confirm_removals if confirm is None else confirm

    all_selected = selections(read_json(manifest_path), repo_path)
    if only:
        if command != "update":
            raise ValueError("skill filtering is only supported with `update`")
        unknown = list(dict.fromkeys(name for name in only if name not in all_selected))
        if unknown:
            label = "skill" if len(unknown) == 1 else "skills"
            raise ValueError(f"unknown or unselected {label}: {', '.join(unknown)}")
        wanted_names = set(only)
        selected = {
            name: all_selected[name] for name in all_selected if name in wanted_names
        }
    else:
        selected = all_selected
    state_dir = home_path / ".local" / "state" / "rig"
    shared_root = home_path / ".agents" / "skills"
    destinations = (
        Destination(
            name=".agents",
            root=shared_root,
            state_file=state_dir / "skills.json",
            state_label="local state",
            legacy_lock_file=home_path / ".agents" / ".skill-lock.json",
        ),
        Destination(
            name=".claude",
            root=home_path / ".claude" / "skills",
            state_file=state_dir / "claude-skills.json",
            state_label="Claude skill state",
            candidate_root=shared_root,
            legacy_links_file=state_dir / "claude-links.json",
            migrate_links=True,
            require_shared_success=True,
        ),
    )

    ctx = _RunContext(
        outcomes=[],
        failures=[],
        pending_removals=[],
        staged_digests={},
        unverified=set(),
    )
    dest_states: list[_DestinationState] = []

    for dest in destinations:
        dest_state = reconcile_destination(
            dest,
            command=command,
            selected=selected,
            fetcher=fetcher,
            dry_run=dry_run,
            adopt_existing=adopt_existing,
            upstream_failures=set(ctx.failures),
            ctx=ctx,
            check_removals=not bool(only),
        )
        dest_states.append(dest_state)

    if ctx.pending_removals:
        items = tuple(plan.item for plan in ctx.pending_removals)
        confirmed = not dry_run and confirm_fn(items)
        if confirmed:
            # Remove mirror/link destinations before primary so legacy symlinks still resolve.
            for plan in reversed(ctx.pending_removals):
                name = plan.item.skill
                target = plan.item.target
                try:
                    if linked(plan.destination.root):
                        raise ValueError("changed during confirmation; preserved")
                    if plan.expected_link is not None:
                        if not matches_link(target, plan.expected_link):
                            raise ValueError("changed during confirmation; preserved")
                        target.unlink()
                    else:
                        if digest(target) != plan.expected_digest:
                            raise ValueError("changed during confirmation; preserved")
                        shutil.rmtree(target)
                    plan.state["skills"].pop(name, None)
                    save_json(plan.destination.state_file, plan.state)
                    ctx.outcomes.append(
                        SkillOutcome(plan.destination.name, name, "removed")
                    )
                except (OSError, ValueError) as error:
                    ctx.failures.append(name)
                    ctx.record_error(plan.destination.name, name, error)
        else:
            for plan in ctx.pending_removals:
                ctx.outcomes.append(
                    SkillOutcome(
                        plan.destination.name,
                        plan.item.skill,
                        "remove_pending",
                    )
                )
                if not dry_run:
                    ctx.failures.append(plan.item.skill)

    for dest_state in dest_states:
        dest = dest_state.destination
        if (
            not dry_run
            and dest.legacy_links_file is not None
            and dest.legacy_links_file.exists()
            and dest_state.legacy_links is not None
        ):
            # Retain ownership only for old links still awaiting migration or removal;
            # targeted updates leave unrelated legacy entries untouched.
            dest_state.legacy_links["links"] = [
                name
                for name in dest_state.legacy_links["links"]
                if (only and name not in selected)
                or (
                    name not in dest_state.state["skills"]
                    and (dest.root / name).is_symlink()
                )
            ]
            save_json(dest.legacy_links_file, dest_state.legacy_links)

    return ReconcileReport(
        command=command,
        dry_run=dry_run,
        selected=tuple(sorted(selected)),
        outcomes=tuple(ctx.outcomes),
        failures=tuple(sorted(set(ctx.failures))),
    )


def format_report(report: ReconcileReport) -> FormattedReport:
    incomplete = len(report.failures)
    action = f"{report.command} plan" if report.dry_run else report.command
    status = "⚠️" if incomplete else "📋" if report.dry_run else "✅"
    summary = (
        f"{status} Skills {action}: {len(report.selected)} selected across .agents and .claude; "
        f"{incomplete} incomplete."
    )
    stdout = [summary]
    stderr: list[str] = []
    dry_labels = {
        "would_install": "WOULD INSTALL",
        "would_update": "WOULD UPDATE",
        "would_adopt": "WOULD ADOPT",
        "would_migrate": "WOULD MIGRATE",
    }
    mutation_labels = {
        "installed": "INSTALLED",
        "updated": "UPDATED",
        "adopted": "ADOPTED",
        "migrated": "MIGRATED",
        "removed": "REMOVED",
    }
    for outcome in report.outcomes:
        prefix = "CLAUDE " if outcome.destination == ".claude" else ""
        if outcome.action == "error":
            stderr.append(f"❌ {prefix}ERROR {outcome.skill}: {outcome.detail}")
            if outcome.diagnostics:
                stderr.append(
                    "\n".join("  " + line for line in outcome.diagnostics.splitlines())
                )
        elif outcome.action == "remove_pending":
            stdout.append(f"⚠️ {prefix}REMOVE pending: {outcome.skill}")
        elif outcome.action == "unverified":
            suffix = f" ({outcome.detail})" if outcome.detail else ""
            stdout.append(f"⚠️ {prefix}UNVERIFIED {outcome.skill}{suffix}")
        elif report.dry_run and outcome.action in dry_labels:
            label = dry_labels[outcome.action]
            suffix = f" ({outcome.detail})" if outcome.detail else ""
            stdout.append(f"📋 {prefix}{label} {outcome.skill}{suffix}")
        elif not report.dry_run and outcome.action in mutation_labels:
            label = mutation_labels[outcome.action]
            stdout.append(f"✅ {prefix}{label} {outcome.skill}")
    return FormattedReport(stdout=tuple(stdout), stderr=tuple(stderr))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["sync", "update"])
    parser.add_argument(
        "skills",
        nargs="*",
        help="optional selected skill names to update",
    )
    parser.add_argument(
        "--manifest", type=Path, default=REPO / "agents" / "skills.json"
    )
    parser.add_argument(
        "--home",
        type=Path,
        default=Path.home(),
        help="destination home (also scopes ownership state)",
    )
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument(
        "--adopt-existing",
        action="store_true",
        help="adopt matching CLI installs or transfer ownership to an identical custom source",
    )
    args = parser.parse_intermixed_args()

    def run() -> int:
        report = reconcile(
            args.command,
            manifest=args.manifest,
            home=args.home,
            repo=REPO,
            dry_run=args.dry_run,
            adopt_existing=args.adopt_existing,
            only=args.skills or None,
        )
        formatted = format_report(report)
        for line in formatted.stdout:
            print(line)
        for line in formatted.stderr:
            print(line, file=sys.stderr)
        return report.exit_code

    # Refuse simultaneous writers, including sync versus explicit update.
    lock = args.home / ".local" / "state" / "rig" / "skills.lock"
    try:
        if args.dry_run:
            return run()
        lock.parent.mkdir(parents=True, exist_ok=True)
        with lock.open("x", encoding="utf-8") as stream:
            stream.write(str(os.getpid()))
        try:
            return run()
        finally:
            lock.unlink()
    except FileExistsError:
        print(
            f"⚠️ Another sync or stale lock exists: {lock}. Inspect before removing it.",
            file=sys.stderr,
        )
        return 1
    except (ValueError, OSError, KeyError, TypeError, EOFError) as error:
        print(f"❌ ERROR: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
