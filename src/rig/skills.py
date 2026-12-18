"""Reconcile selected global skills; downloads are staged through Vercel's CLI."""

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Callable, Generator, Sequence
from contextlib import AbstractContextManager, contextmanager, nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, TypedDict

from rig import tools

SKILLS_CLI = "skills@latest"
SET_UP = "Set up Rig with `rig init` and try again."

type Command = Literal["sync", "update"]
type Action = Literal[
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


class SkillsError(Exception):
    """A fatal skills engine error prevented reconciliation from completing."""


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


type Fetcher = Callable[[list[str], str, Path], Path]
type Confirm = Callable[[Sequence[PendingRemoval]], bool]
type DownloadProgress = Callable[[str, Sequence[str]], AbstractContextManager[object]]


class _Ownership(TypedDict):
    source: str
    digest: str


class _OwnershipState(TypedDict):
    version: Literal[1]
    skills: dict[str, _Ownership]


class _LinkState(TypedDict):
    version: Literal[1]
    links: list[str]


class _Selection(TypedDict):
    source: str
    local: Path | None


@dataclass(frozen=True)
class _Destination:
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
class _ActionPair:
    planned: Action
    completed: Action


@dataclass(frozen=True)
class _RemovalPlan:
    item: PendingRemoval
    destination: _Destination
    state: _OwnershipState
    expected_digest: str | None
    expected_link: Path | None


@dataclass(frozen=True)
class _PendingFetch:
    name: str
    installed_digest: str | None


@dataclass(frozen=True)
class _PendingAdoption:
    name: str
    record: _Ownership


@dataclass(frozen=True)
class _PendingPublish:
    name: str
    candidate: Path
    target: Path
    record: _Ownership
    expected_link: Path | None
    completed_action: Action


@dataclass
class _RunContext:
    outcomes: list[SkillOutcome]
    failures: list[str]
    pending_removals: list[_RemovalPlan]
    staged_digests: dict[str, str]
    unverified: set[str]

    def record_error(self, destination: str, label: str, error: Exception) -> None:
        reason, diagnostics = _format_error(error)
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
    destination: _Destination
    state: _OwnershipState
    legacy_links: _LinkState | None


def _valid_name(name: object) -> bool:
    return isinstance(name, str) and bool(
        re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", name)
    )


def _version_1(value: object) -> bool:
    # JSON true and 1.0 compare equal to 1 but are not schema version 1.
    return type(value) is int and value == 1


def _read_json(path: Path) -> object:
    # Untrusted JSON; callers validate before narrowing to a typed shape.
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def _load_ownership(path: Path, label: str) -> _OwnershipState:
    """Read an ownership state file; a missing or empty file owns nothing."""
    raw = _read_json(path)
    if raw == {}:
        return {"version": 1, "skills": {}}
    if (
        not isinstance(raw, dict)
        or not _version_1(raw.get("version"))
        or not isinstance(raw.get("skills"), dict)
    ):
        raise ValueError(f"invalid {label}: {path}")
    skills_map: dict[str, _Ownership] = {}
    for name, record in raw["skills"].items():
        if (
            not _valid_name(name)
            or not isinstance(record, dict)
            or not isinstance(record.get("source"), str)
            or not isinstance(record.get("digest"), str)
        ):
            raise ValueError(f"invalid ownership entries: {path}")
        skills_map[name] = {
            "source": record["source"],
            "digest": record["digest"],
        }
    return {"version": 1, "skills": skills_map}


def _save_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def _linked(path: Path) -> bool:
    return path.is_symlink() or path.is_junction()


def _exists_or_linked(path: Path) -> bool:
    return path.exists() or _linked(path)


def _matches_link(link: Path, source: Path) -> bool:
    return link.is_symlink() and link.resolve() == source.resolve()


def _digest(path: Path) -> str:
    """Hash relative paths, file contents, and executable bits; reject links."""
    if _linked(path) or not path.is_dir():
        raise ValueError(f"not an ordinary skill directory: {path}")
    result = hashlib.sha256()
    for entry in sorted(path.rglob("*")):
        if _linked(entry):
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


def _selections(manifest: object, repo: Path) -> dict[str, _Selection]:
    if not isinstance(manifest, dict) or not _version_1(manifest.get("version")):
        raise ValueError("expected manifest version 1")
    sources = manifest.get("sources")
    if not isinstance(sources, list) or "custom" in manifest:
        raise TypeError("use one sources list with source and skills entries")
    result: dict[str, _Selection] = {}
    folded: set[str] = set()

    def add(name: object, source: str, local: Path | None = None) -> None:
        if not isinstance(name, str) or not _valid_name(name):
            raise ValueError(f"invalid skill directory name: {name!r}")
        if name.casefold() in folded:
            raise ValueError(f"duplicate skill name: {name}")
        folded.add(name.casefold())
        result[name] = {"source": source, "local": local}

    for entry in sources:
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
                if not isinstance(name, str) or not _valid_name(name):
                    raise ValueError(f"invalid skill directory name: {name!r}")
                local = (container / name).resolve()
                if not local.is_relative_to(container):
                    raise ValueError(f"skill must be inside its local source: {name}")
                relative = local.relative_to(repo.resolve()).as_posix()
                add(name, "local:" + relative, local)
    return result


def _download(
    names: list[str],
    source: str,
    staging: Path,
    *,
    command_name: str | None = None,
) -> Path:
    """Project scope confines CLI file writes to staging, not the global setup."""
    executable = tools.find(command_name, "bunx")
    argv = [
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
    ]
    result = tools.launch(
        command_name,
        "bunx",
        argv,
        capture=True,
        merge_stderr=True,
        cwd=staging,
        timeout=300,
    )
    if result.returncode != 0:
        raise subprocess.CalledProcessError(
            result.returncode,
            argv,
            output=result.stdout.decode("utf-8", errors="replace"),
        )
    return staging / ".agents" / "skills"


def _publish(
    candidate: Path,
    target: Path,
    state: _OwnershipState,
    record: _Ownership,
    state_file: Path,
    expected_link: Path | None = None,
) -> None:
    """Replace one skill and its baseline together; roll back on ordinary errors."""
    with tempfile.TemporaryDirectory(prefix=".rig-", dir=target.parent) as work_dir:
        work = Path(work_dir)
        incoming, backup = work / "new", work / "old"
        shutil.copytree(candidate, incoming)
        old_record = state["skills"].get(target.name)
        had_target = _exists_or_linked(target)
        migrating = expected_link is not None and _matches_link(target, expected_link)
        if (_linked(target) and not migrating) or (
            had_target
            and not migrating
            and (
                old_record is None
                or old_record["source"] != record["source"]
                or _digest(target) != old_record["digest"]
            )
        ):
            raise ValueError("installation changed during download; preserved")
        if had_target:
            target.rename(backup)
        try:
            incoming.rename(target)
            state["skills"][target.name] = record
            _save_json(state_file, state)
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


def _load_legacy_links(path: Path) -> _LinkState:
    raw = _read_json(path)
    if raw == {}:
        return {"version": 1, "links": []}
    if (
        not isinstance(raw, dict)
        or not _version_1(raw.get("version"))
        or not isinstance(raw.get("links"), list)
        or any(not _valid_name(name) for name in raw["links"])
    ):
        raise ValueError(f"invalid Claude link state: {path}")
    return {"version": 1, "links": list(raw["links"])}


def _load_legacy_lock(path: Path) -> dict[str, dict[str, object]]:
    raw = _read_json(path)
    if raw == {}:
        return {}
    if not isinstance(raw, dict):
        raise TypeError(f"invalid legacy skill lock: {path}")
    skills_section = raw.get("skills")
    if not isinstance(skills_section, dict) or any(
        not isinstance(name, str) or not isinstance(entry, dict)
        for name, entry in skills_section.items()
    ):
        raise ValueError(f"invalid legacy skill lock: {path}")
    return skills_section


def _format_error(error: Exception) -> tuple[str, str | None]:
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


def _planned_actions(*, migrating: bool, installed_digest: str | None) -> _ActionPair:
    if migrating:
        return _ActionPair("would_migrate", "migrated")
    if installed_digest is None:
        return _ActionPair("would_install", "installed")
    return _ActionPair("would_update", "updated")


def _check_safe_root(dest: _Destination) -> None:
    if _linked(dest.root) or (dest.root.exists() and any(dest.root.glob(".rig-*"))):
        raise ValueError(
            f"linked {dest.name} skills root or interrupted operation in {dest.root}; "
            "inspect before retrying"
        )


def _resolve_candidate(
    dest: _Destination, name: str, local: Path | None, *, dry_run: bool
) -> Path | None:
    if dest.candidate_root is not None:
        if dry_run and local is not None:
            return local
        return dest.candidate_root / name
    return local


def _reconcile_destination(
    dest: _Destination,
    *,
    command: Command,
    selected: dict[str, _Selection],
    fetcher: Fetcher,
    on_download: DownloadProgress,
    dry_run: bool,
    adopt_existing: bool,
    upstream_failures: set[str],
    ctx: _RunContext,
    check_removals: bool = True,
    check_download_tool: Callable[[], None] | None = None,
) -> _DestinationState:
    state = _load_ownership(dest.state_file, dest.state_label)
    records = state["skills"]
    legacy_lock = (
        _load_legacy_lock(dest.legacy_lock_file)
        if dest.legacy_lock_file is not None
        else {}
    )
    legacy_links = (
        _load_legacy_links(dest.legacy_links_file)
        if dest.legacy_links_file is not None
        else None
    )

    _check_safe_root(dest)

    pending_adoptions: list[_PendingAdoption] = []
    pending_publishes: list[_PendingPublish] = []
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
            migrating = expected_link is not None and _matches_link(
                target, expected_link
            )
            target_exists = _exists_or_linked(target)
            installed_digest = (
                None if migrating or not target_exists else _digest(target)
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
                else _digest(candidate)
                if candidate is not None and candidate_ready
                else None
            )

            if previous and previous["source"] != source and target_exists:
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
                if dry_run:
                    ctx.outcomes.append(SkillOutcome(dest.name, name, "would_adopt"))
                else:
                    pending_adoptions.append(
                        _PendingAdoption(
                            name, {"source": source, "digest": installed_digest}
                        )
                    )
                if wanted is not None and installed_digest == wanted:
                    continue

            actions = _planned_actions(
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
                record: _Ownership = {"source": source, "digest": wanted}
                pending_publishes.append(
                    _PendingPublish(
                        name=name,
                        candidate=candidate,
                        target=target,
                        record=record,
                        expected_link=expected_link if migrating else None,
                        completed_action=actions.completed,
                    )
                )
            else:
                pending_fetches.setdefault(source, []).append(
                    _PendingFetch(name, installed_digest)
                )
        except (ValueError, OSError, subprocess.SubprocessError) as error:
            ctx.failures.append(name)
            ctx.record_error(dest.name, name, error)

    # Verify external download tooling before writing any local changes so a
    # missing `bunx` aborts cleanly without leaving unreported partial writes.
    if pending_fetches and check_download_tool is not None:
        check_download_tool()

    for adoption in pending_adoptions:
        try:
            records[adoption.name] = adoption.record
            _save_json(dest.state_file, state)
            ctx.outcomes.append(SkillOutcome(dest.name, adoption.name, "adopted"))
        except (ValueError, OSError) as error:
            ctx.failures.append(adoption.name)
            ctx.record_error(dest.name, adoption.name, error)

    for publish_item in pending_publishes:
        try:
            dest.root.mkdir(parents=True, exist_ok=True)
            _publish(
                publish_item.candidate,
                publish_item.target,
                state,
                publish_item.record,
                dest.state_file,
                expected_link=publish_item.expected_link,
            )
            ctx.outcomes.append(
                SkillOutcome(
                    dest.name, publish_item.name, publish_item.completed_action
                )
            )
        except (ValueError, OSError, subprocess.SubprocessError) as error:
            ctx.failures.append(publish_item.name)
            ctx.record_error(dest.name, publish_item.name, error)

    for source, items in pending_fetches.items():
        remote_source = source.removeprefix("remote:")
        names = [item.name for item in items]
        try:
            with tempfile.TemporaryDirectory(prefix="rig-fetch-") as staging:
                with on_download(remote_source, names):
                    downloaded = fetcher(names, remote_source, Path(staging))
                for item in items:
                    try:
                        if _linked(dest.root):
                            raise ValueError(
                                "installation changed during download; preserved"
                            )
                        target = dest.root / item.name
                        candidate = downloaded / item.name
                        # Verify each request: the CLI may silently skip missing names.
                        wanted = _digest(candidate)
                        ctx.staged_digests[item.name] = wanted
                        actual = _digest(target) if _exists_or_linked(target) else None
                        if actual != item.installed_digest:
                            raise ValueError(
                                "installation changed during download; preserved"
                            )
                        if wanted == item.installed_digest:
                            ctx.outcomes.append(
                                SkillOutcome(dest.name, item.name, "unchanged")
                            )
                            continue
                        actions = _planned_actions(
                            migrating=False, installed_digest=item.installed_digest
                        )
                        if dry_run:
                            ctx.outcomes.append(
                                SkillOutcome(dest.name, item.name, actions.planned)
                            )
                            continue
                        dest.root.mkdir(parents=True, exist_ok=True)
                        record = {"source": source, "digest": wanted}
                        _publish(candidate, target, state, record, dest.state_file)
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
                if not _exists_or_linked(target):
                    if not dry_run and name in records:
                        del records[name]
                        _save_json(dest.state_file, state)
                    continue
                expected_link = (
                    dest.candidate_root / name
                    if dest.migrate_links
                    and dest.candidate_root is not None
                    and name in legacy_link_names
                    and _matches_link(target, dest.candidate_root / name)
                    else None
                )
                if expected_link is None:
                    if (
                        name not in records
                        or _digest(target) != records[name]["digest"]
                    ):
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


@contextmanager
def _writer_lock(home: Path, *, dry_run: bool) -> Generator[None]:
    """Refuse simultaneous writers, including sync versus explicit update."""
    if dry_run:
        yield
        return
    lock = home / ".local" / "state" / "rig" / "skills.lock"
    try:
        lock.parent.mkdir(parents=True, exist_ok=True)
        stream = lock.open("x", encoding="utf-8")
    except FileExistsError as error:
        raise SkillsError(
            f"Another sync or stale lock exists: {lock}. Inspect before removing it."
        ) from error
    except OSError as error:
        raise SkillsError(f"could not create skills lock at {lock}: {error}") from error
    failed = False
    try:
        try:
            with stream:
                stream.write(str(os.getpid()))
        except OSError as error:
            raise SkillsError(
                f"could not write skills lock at {lock}: {error}"
            ) from error
        yield
    except BaseException:
        failed = True
        raise
    finally:
        try:
            lock.unlink(missing_ok=True)
        except OSError as error:
            if not failed:
                raise SkillsError(
                    f"could not remove skills lock at {lock}: {error}"
                ) from error


def _reconcile(
    command: Command,
    *,
    repo: Path,
    home: Path,
    dry_run: bool = False,
    adopt_existing: bool = False,
    only: Sequence[str] | None = None,
    confirm: Confirm | None = None,
    on_download: DownloadProgress | None = None,
    fetcher: Fetcher | None = None,
) -> ReconcileReport:
    confirm_fn: Confirm = (lambda _removals: False) if confirm is None else confirm
    progress_fn: DownloadProgress = (
        (lambda _source, _names: nullcontext()) if on_download is None else on_download
    )
    caller = f"skills {command}"
    active_fetcher: Fetcher = (
        (
            lambda names, source, staging: _download(
                names, source, staging, command_name=caller
            )
        )
        if fetcher is None
        else fetcher
    )

    with _writer_lock(home, dry_run=dry_run):
        try:
            manifest_path = repo / "agents" / "skills.json"
            if not manifest_path.is_file():
                raise SkillsError(
                    f"could not find skill selection manifest at {manifest_path}. {SET_UP}"
                )
            all_selected = _selections(_read_json(manifest_path), repo)
            if only:
                unknown = list(
                    dict.fromkeys(name for name in only if name not in all_selected)
                )
                if unknown:
                    label = "skill" if len(unknown) == 1 else "skills"
                    raise ValueError(
                        f"unknown or unselected {label}: {', '.join(unknown)}"
                    )
                wanted_names = set(only)
                selected = {
                    name: all_selected[name]
                    for name in all_selected
                    if name in wanted_names
                }
            else:
                selected = all_selected

            state_dir = home / ".local" / "state" / "rig"
            shared_root = home / ".agents" / "skills"
            destinations = (
                _Destination(
                    name=".agents",
                    root=shared_root,
                    state_file=state_dir / "skills.json",
                    state_label="local state",
                    legacy_lock_file=home / ".agents" / ".skill-lock.json",
                ),
                _Destination(
                    name=".claude",
                    root=home / ".claude" / "skills",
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

            def check_download_tool() -> None:
                tools.find(caller, "bunx")

            for dest in destinations:
                dest_state = _reconcile_destination(
                    dest,
                    command=command,
                    selected=selected,
                    fetcher=active_fetcher,
                    on_download=progress_fn,
                    dry_run=dry_run,
                    adopt_existing=adopt_existing,
                    upstream_failures=set(ctx.failures),
                    ctx=ctx,
                    check_removals=not bool(only),
                    check_download_tool=check_download_tool
                    if fetcher is None
                    else None,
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
                            if _linked(plan.destination.root):
                                raise ValueError(
                                    "changed during confirmation; preserved"
                                )
                            if plan.expected_link is not None:
                                if not _matches_link(target, plan.expected_link):
                                    raise ValueError(
                                        "changed during confirmation; preserved"
                                    )
                                target.unlink()
                            else:
                                if _digest(target) != plan.expected_digest:
                                    raise ValueError(
                                        "changed during confirmation; preserved"
                                    )
                                shutil.rmtree(target)
                            plan.state["skills"].pop(name, None)
                            _save_json(plan.destination.state_file, plan.state)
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
                    _save_json(dest.legacy_links_file, dest_state.legacy_links)

            return ReconcileReport(
                command=command,
                dry_run=dry_run,
                selected=tuple(sorted(selected)),
                outcomes=tuple(ctx.outcomes),
                failures=tuple(sorted(set(ctx.failures))),
            )
        except SkillsError:
            raise
        except (ValueError, OSError, KeyError, TypeError) as error:
            raise SkillsError(str(error)) from error


def sync(
    repo: Path,
    home: Path,
    *,
    dry_run: bool = False,
    adopt_existing: bool = False,
    confirm: Confirm | None = None,
    on_download: DownloadProgress | None = None,
    fetcher: Fetcher | None = None,
) -> ReconcileReport:
    """Install missing selections and refresh custom skills; keep downloaded versions."""
    return _reconcile(
        "sync",
        repo=repo,
        home=home,
        dry_run=dry_run,
        adopt_existing=adopt_existing,
        confirm=confirm,
        on_download=on_download,
        fetcher=fetcher,
    )


def update(
    repo: Path,
    home: Path,
    *,
    only: Sequence[str] | None = None,
    dry_run: bool = False,
    confirm: Confirm | None = None,
    on_download: DownloadProgress | None = None,
    fetcher: Fetcher | None = None,
) -> ReconcileReport:
    """Refresh selected downloaded skills from upstream."""
    return _reconcile(
        "update",
        repo=repo,
        home=home,
        only=only,
        dry_run=dry_run,
        confirm=confirm,
        on_download=on_download,
        fetcher=fetcher,
    )
