"""Conservative local recovery for existing Shared Library mirrors."""

from __future__ import annotations

from contextlib import nullcontext
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
from typing import Any

from ._cleanup import generation, removal_evidence
from .exceptions import PhotosServiceException
from .state import (
    SYNC_STATE_DIRECTORY,
    SQLitePhotoSyncState,
    SyncedPhotoResource,
    lock_photo_destination,
)
from .sync import (
    PhotoSyncOptions,
    _claim_scope,
    _claimant,
    _file_identity,
    _owned_verified,
    _path_key,
    _resolve_library,
    _safe_target_path,
    _sync_cursor,
    _verified_file,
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


def _stash(
    root: Path, source: Path, entry: SyncedPhotoResource, identity: str
) -> RecoveryItem:
    """Write the receipt before detaching the file into a fresh private directory."""
    token = secrets.token_hex(16)
    slot = root / token
    slot.mkdir(mode=0o700, parents=True)
    receipt = {"path": entry.relative_path, "digest": entry.local_digest}
    with (slot / "receipt.json").open("x", encoding="utf-8") as handle:
        json.dump(receipt, handle)
        handle.flush()
        os.fsync(handle.fileno())
    payload = slot / "media"
    source.rename(payload)
    if (
        not _verified_file(payload, entry)
        or _file_identity(payload).rsplit(":", 1)[0] != identity.rsplit(":", 1)[0]
    ):
        raise PhotosServiceException(
            f"Unexpected file preserved for manual recovery in {slot}."
        )
    return RecoveryItem(entry.relative_path, "moved", token)


def _review_entry(
    options: PhotoSyncOptions,
    registry: SQLitePhotoSyncState,
    scope: str,
    entry: SyncedPhotoResource,
    move: bool,
) -> RecoveryItem:
    name = entry.relative_path
    source = _safe_target_path(options.directory, name)
    claim = registry.get_resource(_path_key(name), "path")
    claimant = _claimant(scope, entry.asset_id, entry.resource_key)
    if (
        entry.archived
        or not claim
        or claim.archived
        or not claim.file_identity
        or not _owned_verified(registry, claimant, source, entry)
        or source.stat().st_nlink != 1
    ):
        return RecoveryItem(name, "protected")
    if not move:
        return RecoveryItem(name, "candidate")
    return _stash(_storage(options.directory), source, entry, claim.file_identity)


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
        for entry in entries:
            if entry.asset_id not in missing:
                continue
            if not missing[entry.asset_id]:
                results.append(RecoveryItem(entry.relative_path, "unconfirmed"))
                continue
            ready = previous.get(entry.asset_id) == missing[entry.asset_id]
            if move and ready and _sync_cursor(library, None) != cursor:
                raise PhotosServiceException("Shared Library changed before recovery.")
            item = _review_entry(options, registry, scope, entry, move and ready)
            if move and item.status == "candidate":
                item = RecoveryItem(entry.relative_path, "awaiting-second-scan")
            results.append(item)
            if item.status == "moved":
                state.delete_resource(entry.asset_id, entry.resource_key)
                registry.delete_resource(_path_key(entry.relative_path), "path")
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
    with lock_photo_destination(directory):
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
