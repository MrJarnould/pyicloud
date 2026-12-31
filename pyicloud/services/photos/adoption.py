"""Verify existing Photos mirror files without modifying their contents."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterator
from contextlib import closing, nullcontext
from dataclasses import dataclass, replace
from datetime import datetime, timezone
import hashlib
import os
from pathlib import Path
import stat
from typing import Any

from ._zone_identity import bound_zone
from .constants import PRIMARY_ZONE
from .exceptions import PhotosServiceException
from .models import PhotoResource
from .state import (
    SYNC_STATE_DIRECTORY,
    PhotoSyncState,
    SQLitePhotoSyncState,
    SyncedPhotoResource,
    create_photo_sync_state,
    lock_photo_destination,
)
from .sync import (
    PhotoSyncOptions,
    _claim_scope,
    _claimant,
    _download_source,
    _path_key,
    _render_relative_path,
    _resolve_library,
    _safe_target_path,
    _stat_identity,
    _store_claim,
    _sync_cursor,
)


@dataclass(frozen=True, slots=True)
class AdoptionItem:
    """Outcome for a resource at its expected mirror path."""

    asset_id: str
    resource_key: str
    path: str
    status: str


@dataclass(frozen=True, slots=True)
class _Candidate:
    asset: Any
    resource: PhotoResource
    path: str

    def item(self, status: str) -> AdoptionItem:
        """Describe this candidate and its verification outcome."""
        return AdoptionItem(self.asset.id, self.resource.key, self.path, status)


def _identity(
    service: Any, library: Any, options: PhotoSyncOptions
) -> tuple[str, str, dict[str, str]]:
    account = service.params.get("dsid")
    zone = bound_zone(library) if getattr(library, "zone_id", None) else {}
    database = getattr(library, "database_scope", None)
    kind = getattr(library, "scope", None)
    if (
        not account
        or not zone.get("ownerRecordName")
        or getattr(library, "indexing_state", None) != "FINISHED"
        or not (
            (
                kind == "private"
                and database == "private"
                and options.library == "root"
                and zone.get("zoneName") == PRIMARY_ZONE["zoneName"]
            )
            or (
                kind == "shared-library"
                and database in ("private", "shared")
                and options.library == f"shared:{zone.get('zoneName')}"
            )
        )
    ):
        raise PhotosServiceException(
            "Adoption requires an identified, indexed Photos library "
            "with a verified zone owner."
        )
    return hashlib.sha256(str(account).encode()).hexdigest(), database, zone


def _inventory(library: Any, options: PhotoSyncOptions) -> dict[str, list[_Candidate]]:
    album = library.all
    expected = len(album)
    seen: set[str] = set()
    groups: dict[str, list[_Candidate]] = defaultdict(list)
    for asset in album.photos:
        if not asset.id or asset.id in seen:
            raise PhotosServiceException("Ambiguous Photos inventory.")
        seen.add(asset.id)
        # Include unavailable originals in collision detection when metadata exists.
        for key in ("original", "original_video"):
            resource = asset.resources.get(key)
            if resource is None:
                continue
            if resource.key != key:
                raise PhotosServiceException("Ambiguous Photos resource identity.")
            path = _render_relative_path(asset, resource, options.folder_structure)
            groups[_path_key(path)].append(_Candidate(asset, resource, path))
    if len(seen) != expected or len(album) != expected:
        raise PhotosServiceException("Incomplete Photos inventory.")
    return groups


def _regular_identity(path: Path, size: int) -> str:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size != size:
        raise OSError("Unverified local file.")
    return _stat_identity(info)


def _local_digest(path: Path, size: int) -> tuple[str, str]:
    identity = _regular_identity(path, size)
    # Refuse symlinks and special files before reading, even if replaced after
    # the initial path check. Non-blocking open avoids waiting on a named pipe.
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_BINARY", 0)
    )
    fd = os.open(path, flags)
    with os.fdopen(fd, "rb") as handle:
        if _stat_identity(os.fstat(handle.fileno())) != identity:
            raise OSError("Local mirror changed.")
        digest = hashlib.sha256()
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
        if (
            _stat_identity(os.fstat(handle.fileno())) != identity
            or _regular_identity(path, size) != identity
        ):
            raise OSError("Local mirror changed.")
    return digest.hexdigest(), identity


def _remote_digest(candidate: _Candidate, options: PhotoSyncOptions) -> str | None:
    resource = candidate.resource
    original = replace(resource)
    source = _download_source(candidate.asset, resource.key, options)
    if source is None:
        return None
    digest = hashlib.sha256()
    count = 0
    if isinstance(source, bytes):
        digest.update(source)
        count = len(source)
    else:
        with closing(source):
            for chunk in source:
                count += len(chunk)
                if resource.size is None or count > resource.size:
                    return None
                digest.update(chunk)
    # A refreshed or changed rendition must be evaluated on another pass.
    if (
        count != original.size
        or candidate.asset.resources.get(resource.key) != original
    ):
        return None
    return digest.hexdigest()


def _verify_candidate(
    candidate: _Candidate, options: PhotoSyncOptions
) -> tuple[AdoptionItem, SyncedPhotoResource | None]:
    resource = candidate.resource
    if not resource.url or not resource.size or resource.size <= 0:
        return candidate.item("unavailable"), None
    try:
        path = _safe_target_path(options.directory, candidate.path)
        if not path.exists():
            return candidate.item("missing"), None
        digest, identity = _local_digest(path, resource.size)
    except (PhotosServiceException, OSError):
        return candidate.item("protected"), None
    remote = _remote_digest(candidate, options)
    if remote is None or remote != digest:
        return candidate.item("content-mismatch"), None
    try:
        if (
            _safe_target_path(options.directory, candidate.path) != path
            or _regular_identity(path, resource.size) != identity
        ):
            return candidate.item("protected"), None
    except (PhotosServiceException, OSError):
        return candidate.item("protected"), None
    return candidate.item("verified"), SyncedPhotoResource(
        asset_id=candidate.asset.id,
        resource_key=resource.key,
        relative_path=candidate.path,
        size=resource.size,
        checksum=resource.checksum,
        file_checksum=resource.file_checksum,
        downloaded_at=datetime.now(timezone.utc).isoformat(),
        local_digest=digest,
        source_digest=digest,
        file_identity=identity,
        archived=True,
    )


def _review(
    groups: dict[str, list[_Candidate]],
    options: PhotoSyncOptions,
    state: PhotoSyncState,
    registry: PhotoSyncState,
) -> Iterator[tuple[AdoptionItem, SyncedPhotoResource | None]]:
    tracked = {_path_key(entry.relative_path) for entry in state.iter_resources()}
    for key, candidates in groups.items():
        for candidate in candidates:
            if len(candidates) != 1:
                yield candidate.item("ambiguous"), None
            elif (
                state.get_resource(candidate.asset.id, candidate.resource.key)
                is not None
            ):
                yield candidate.item("tracked"), None
            elif key in tracked or registry.get_resource(key, "path") is not None:
                yield candidate.item("protected"), None
            else:
                yield _verify_candidate(candidate, options)


def _has_owner(state: PhotoSyncState, owner: str) -> bool:
    return isinstance(state, SQLitePhotoSyncState) and state.has_owner(owner)


def adopt_photo_mirror(
    service: Any, options: PhotoSyncOptions, *, apply: bool = False
) -> list[AdoptionItem]:
    """Report or record byte-verified originals, preserving existing local media.

    Adopting establishes a protected local archive, never cleanup authority.
    It does not record a completed sync cursor.
    """
    base = PhotoSyncOptions(
        options.directory,
        library=options.library,
        folder_structure=options.folder_structure,
    )
    if (
        options != base
        or not options.directory.is_dir()
        or options.directory.is_symlink()
    ):
        raise PhotosServiceException(
            "Adoption requires an existing unfiltered default mirror."
        )
    root = options.directory / SYNC_STATE_DIRECTORY
    manifest = options.state_path()
    paths = root / "paths.sqlite3"
    if any(
        path.is_symlink() for path in (root, manifest, paths, root / "writer.sqlite3")
    ):
        raise PhotosServiceException("Refusing redirected Photos adoption state.")
    library = _resolve_library(service, options.library)
    binding = _identity(service, library, options)
    owner = binding[0]
    scope = _claim_scope(options, owner, library)
    with lock_photo_destination(options.directory) if apply else nullcontext():
        existed = manifest.exists()
        with (
            create_photo_sync_state(
                manifest, ephemeral=not apply and not existed, preview=not apply
            ) as state,
            create_photo_sync_state(
                paths, ephemeral=not apply and not paths.exists(), preview=not apply
            ) as registry,
        ):
            if existed and not _has_owner(state, owner):
                raise PhotosServiceException(
                    "Existing Photos mirror belongs to an unknown or different account."
                )
            if apply and not state.bind_owner(owner):
                raise PhotosServiceException(
                    "Photos mirror belongs to another account."
                )
            cursor = _sync_cursor(library, service)
            if not cursor:
                raise PhotosServiceException(
                    "A stable Photos library token is required."
                )
            reviewed = list(
                _review(_inventory(library, options), options, state, registry)
            )
            if (
                _sync_cursor(library, service) != cursor
                or _identity(service, library, options) != binding
            ):
                raise PhotosServiceException("Photos library changed during adoption.")
            if not apply:
                return [item for item, _ in reviewed]
            state.set_sync_cursor(None)
            results = []
            for item, entry in reviewed:
                if entry is not None:
                    try:
                        path = _safe_target_path(options.directory, entry.relative_path)
                        if (
                            _regular_identity(path, entry.size or 0)
                            != entry.file_identity
                        ):
                            raise OSError("Local mirror changed.")
                    except (OSError, PhotosServiceException):
                        results.append(replace(item, status="protected"))
                        continue
                    _store_claim(
                        registry,
                        _claimant(scope, entry.asset_id, entry.resource_key),
                        entry,
                    )
                    state.upsert_resource(entry)
                    item = replace(item, status="adopted")
                results.append(item)
            return results
