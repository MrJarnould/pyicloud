"""Conservative local recovery for existing Shared Library mirrors."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import dataclass
from functools import partial
import hashlib
import json
import os
from pathlib import Path
import re
from typing import Any

from ._cleanup import generation, removal_evidence
from ._cleanup_group import (
    asset_groups,
    move_cleanup_group,
)
from .exceptions import PhotosServiceException
from .state import (
    SYNC_STATE_DIRECTORY,
    SQLitePhotoSyncState,
    SyncedPhotoResource,
    lock_photo_destination,
    require_no_pending_cleanup,
)
from .sync import (
    PhotoSyncOptions,
    _claim_scope,
    _cleanup_plan,
    _commit_cleanup_group,
    _refresh_rolled_back_claims,
    _resolve_library,
    _safe_cleanup_source,
    _safe_target_path,
    _sync_cursor,
    _verified_file,
    _verify_cleanup_member,
)


@dataclass(frozen=True, slots=True)
class RecoveryItem:
    """A local path and the outcome of an inspection or recovery operation."""

    path: str
    status: str
    recovery_id: str = ""


def _storage(directory: Path) -> Path:
    root = directory.resolve() / SYNC_STATE_DIRECTORY
    recovery = root / "recovery"
    if any(
        path.is_symlink()
        for path in (root, recovery, root / "writer.sqlite3", root / "paths.sqlite3")
    ):
        raise PhotosServiceException("Refusing redirected Photos recovery state.")
    return recovery


def _inventory(library: Any) -> dict[str, str]:
    album = library.all
    expected = len(album)
    present = {asset.id: getattr(asset, "master_id", "") for asset in album.photos}
    if not all(present) or expected != len(present) or len(present) != len(album):
        raise PhotosServiceException("Incomplete Shared Library inventory.")
    return present


def _removed(
    library: Any, entries: list[SyncedPhotoResource], move: bool
) -> tuple[dict[str, str], str]:
    cursor = _sync_cursor(library, None)
    present = _inventory(library)
    if move and present != _inventory(library):
        raise PhotosServiceException("Shared Library inventories disagree.")
    missing = {entry.asset_id for entry in entries} - present.keys()
    evidence = removal_evidence(library, missing, set(present.values()))
    confirmed = {name: evidence.get(name, "") for name in missing}
    if not cursor or _sync_cursor(library, None) != cursor:
        raise PhotosServiceException("Shared Library changed during inspection.")
    return confirmed, cursor


def _review_group(
    options: PhotoSyncOptions,
    state: SQLitePhotoSyncState,
    registry: SQLitePhotoSyncState,
    scope: str,
    group: list[SyncedPhotoResource],
    *,
    revision: str,
    previous: str | None,
    move: bool,
    stable: Callable[[], bool],
) -> list[RecoveryItem]:
    if not revision:
        return [RecoveryItem(entry.relative_path, "unconfirmed") for entry in group]
    members, _reason = _cleanup_plan(options.directory, registry, scope, group)
    if not members:
        return [RecoveryItem(entry.relative_path, "protected") for entry in group]
    if not move or previous != revision:
        status = "awaiting-second-scan" if move else "candidate"
        return [RecoveryItem(entry.relative_path, status) for entry in group]
    if not stable():
        raise PhotosServiceException("Shared Library changed before recovery.")
    moved = move_cleanup_group(
        options.directory,
        members,
        scope=scope,
        verify=_verify_cleanup_member,
        safe_source=partial(_safe_cleanup_source, options.directory),
        stable=stable,
        commit=partial(_commit_cleanup_group, state, registry, group),
        recovery_root=_storage(options.directory),
    )
    if moved is None:
        _refresh_rolled_back_claims(options.directory, state, registry, scope, members)
        if not stable():
            raise PhotosServiceException("Shared Library changed during recovery.")
        return [RecoveryItem(entry.relative_path, "move-failed") for entry in group]
    return [
        RecoveryItem(item.member.entry.relative_path, "moved", item.recovery_id)
        for item in moved
    ]


def shared_cleanup(
    service: Any, options: PhotoSyncOptions, *, move: bool = False
) -> list[RecoveryItem]:
    """Report confirmed local orphans or explicitly move them into recovery."""
    base = PhotoSyncOptions(
        options.directory,
        library=options.library,
        folder_structure=options.folder_structure,
    )
    if options != base:
        raise PhotosServiceException("Cleanup requires an unfiltered default mirror.")
    root = _storage(options.directory)
    manifest = options.state_path()
    paths = root.parent / "paths.sqlite3"
    account = service.params.get("dsid")
    if (
        not account
        or manifest.is_symlink()
        or not manifest.is_file()
        or not paths.is_file()
    ):
        raise PhotosServiceException(
            "An identified account and existing mirror are required."
        )
    library = _resolve_library(service, options.library)
    zone_id = getattr(library, "zone_id", None) or {}
    zone = zone_id.get("zoneName")
    database = getattr(library, "database_scope", None)
    if (
        getattr(library, "scope", None) != "shared-library"
        or not zone
        or database not in ("private", "shared")
        or (database == "shared" and not zone_id.get("ownerRecordName"))
        or options.library != f"shared:{zone}"
        or library.indexing_state != "FINISHED"
    ):
        raise PhotosServiceException("Select an indexed Shared Library.")
    owner = hashlib.sha256(str(account).encode()).hexdigest()
    scope = _claim_scope(options, owner, library)
    results = []
    with (
        lock_photo_destination(options.directory) if move else nullcontext(),
        SQLitePhotoSyncState(manifest, preview=not move) as state,
        SQLitePhotoSyncState(paths, preview=not move) as registry,
    ):
        require_no_pending_cleanup(options.directory)
        if not state.has_owner(owner) or not state.get_sync_cursor():
            raise PhotosServiceException(
                "A completed sync for this account is required."
            )
        entries = list(state.iter_resources())
        previous = generation(state, {} if move else None)
        missing, cursor = _removed(library, entries, move)
        if _claim_scope(options, owner, library) != scope:
            raise PhotosServiceException(
                "Shared Library identity changed during inspection."
            )

        def stable() -> bool:
            return (
                _sync_cursor(library, None) == cursor
                and _claim_scope(options, owner, library) == scope
            )

        for group in asset_groups(entries):
            asset_id = group[0].asset_id
            if asset_id in missing:
                results.extend(
                    _review_group(
                        options,
                        state,
                        registry,
                        scope,
                        group,
                        revision=missing[asset_id],
                        previous=previous.get(asset_id),
                        move=move,
                        stable=stable,
                    )
                )
        if move:
            generation(state, missing)
    return results


def _receipt(slot: Path) -> SyncedPhotoResource:
    receipt = slot / "receipt.json"
    if slot.is_symlink() or receipt.is_symlink() or not receipt.is_file():
        raise PhotosServiceException("Unavailable recovery receipt.")
    data = json.loads(receipt.read_text(encoding="utf-8"))
    name = data["path"]
    if not name or Path(name).is_absolute() or ".." in Path(name).parts:
        raise PhotosServiceException("Invalid recovery path.")
    return SyncedPhotoResource("", "", name, local_digest=data["digest"])


def inspect_recovery(directory: Path) -> list[RecoveryItem]:
    """List retained files offline, including any needing manual attention."""
    root = _storage(directory)
    if not root.exists():
        return []
    items = []
    for slot in sorted(root.iterdir()):
        try:
            entry = _receipt(slot)
            status = (
                "available" if _verified_file(slot / "media", entry) else "unverified"
            )
            items.append(RecoveryItem(entry.relative_path, status, slot.name))
        except (PhotosServiceException, OSError, ValueError, TypeError, KeyError):
            items.append(RecoveryItem("", "unverified", slot.name))
    return items


def restore_photo(directory: Path, recovery_id: str) -> RecoveryItem:
    """Restore one verified resource offline without replacing any existing path."""
    root = _storage(directory)
    if not re.fullmatch("[a-f0-9]{32}", recovery_id) or not root.is_dir():
        raise PhotosServiceException("Invalid Photos recovery ID.")
    with lock_photo_destination(directory, allow_pending_cleanup=True):
        slot = root / recovery_id
        entry = _receipt(slot)
        source = slot / "media"
        target = _safe_target_path(directory, entry.relative_path)
        if not _verified_file(source, entry):
            raise PhotosServiceException("Cannot verify recovery file.")
        target.parent.mkdir(parents=True, exist_ok=True)
        os.link(source, target, follow_symlinks=False)
        if not _verified_file(target, entry):
            raise PhotosServiceException("Cannot verify restored file.")
        source.unlink()
        (slot / "receipt.json").unlink()
        slot.rmdir()
        return RecoveryItem(entry.relative_path, "restored", recovery_id)
