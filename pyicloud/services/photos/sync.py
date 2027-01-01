"""State-backed sync pipeline for the modern Photos service."""

from __future__ import annotations

from collections.abc import Callable, Generator, Iterable, Iterator, Sized
from contextlib import ExitStack, closing
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta, timezone
import errno
from fnmatch import fnmatchcase
from functools import partial
import hashlib
from heapq import nlargest
import json
import logging
import os
from pathlib import Path, PurePosixPath
import re
import tempfile
import time
from typing import Any, cast
import unicodedata

from ._dates import _date_bound_utc
from ._destinations import DestinationRoots
from .constants import (
    legacy_shared_stream_unsupported_message,
    unsupported_shared_library_album_message,
)
from .exceptions import PhotosServiceException
from .materialize import (
    apply_align_raw_policy,
    has_exportable_xmp,
    matches_xmp_export,
    set_exif_datetime_if_missing,
    verified_xmp_sidecar,
    write_xmp_sidecar,
)
from .models import PhotoResource
from .state import (
    SYNC_STATE_DIRECTORY,
    PhotoSyncState,
    SyncedPhotoResource,
    create_photo_sync_state,
    lock_photo_destination,
)

DEFAULT_FOLDER_STRUCTURE = "none"
PRIMARY_SYNC_VERSIONS = {"original", "medium", "thumb"}
LIVE_PHOTO_SYNC_VERSIONS = {"original", "medium", "thumb"}
UNSAFE_PATH_COMPONENT_CHARS = re.compile(r"[\x00-\x1f/\\:]+")
_LOGGER = logging.getLogger(__name__)


@dataclass(slots=True, frozen=True)
class PhotoSyncOptions:
    """Options controlling a photos sync target and materialization policy."""

    directory: Path
    state_dir: Path | None = None
    library: str = "root"
    albums: tuple[str, ...] = ()
    size: str = "original"
    live_photo_size: str = "original"
    folder_structure: str = DEFAULT_FOLDER_STRUCTURE
    recent: int | None = None
    until_found: int | None = None
    skip_videos: bool = False
    skip_live_photos: bool = False
    align_raw: str = "as-is"
    xmp_sidecar: bool = False
    set_exif_datetime: bool = False
    keep_icloud_recent_days: int | None = None
    only_print_filenames: bool = False
    dry_run: bool = False
    auto_delete: bool = False
    resume: bool = False

    skip_screenshots: bool = False
    videos_only: bool = False
    include_filename: tuple[str, ...] = ()
    exclude_filename: tuple[str, ...] = ()
    since: date | datetime | None = None
    until: date | datetime | None = None
    video_directory: str = ""
    screenshot_directory: str = ""
    live_photo_directory: str = ""
    xmp_only: bool = False
    latest: int | None = None
    video_root: Path | None = None
    screenshot_root: Path | None = None
    live_photo_root: Path | None = None

    def selection_payload(self) -> dict[str, Any]:
        """Keep legacy target keys unchanged when selection is disabled."""
        values = {
            "skip_screenshots": self.skip_screenshots,
            "videos_only": self.videos_only,
            "include_filename": sorted({
                _path_key(pattern) for pattern in self.include_filename
            }),
            "exclude_filename": sorted({
                _path_key(pattern) for pattern in self.exclude_filename
            }),
            "since": str(_date_bound_utc(self.since)) if self.since else None,
            "until": str(_date_bound_utc(self.until)) if self.until else None,
            "video_directory": self.video_directory,
            "screenshot_directory": self.screenshot_directory,
            "live_photo_directory": self.live_photo_directory,
            **{
                key: str(root.resolve())
                for key, root in (
                    ("video_root", self.video_root),
                    ("screenshot_root", self.screenshot_root),
                    ("live_photo_root", self.live_photo_root),
                )
                if root is not None
            },
            "xmp_only": self.xmp_only,
            "latest": self.latest,
        }
        return {key: value for key, value in values.items() if value}

    def normalized_albums(self) -> tuple[str, ...]:
        """Return a stable album selection tuple."""

        return tuple(sorted(album for album in self.albums if album))

    def target_payload(self) -> dict[str, Any]:
        """Return the persisted sync-target identity payload."""

        return {
            "library": self.library,
            "albums": self.normalized_albums(),
            "directory": str(self.directory.resolve()),
            "size": self.size,
            "live_photo_size": self.live_photo_size,
            "folder_structure": self.folder_structure,
            "recent": self.recent,
            "skip_videos": self.skip_videos,
            "skip_live_photos": self.skip_live_photos,
            "align_raw": self.align_raw,
            **self.selection_payload(),
        }

    def target_key(self) -> str:
        """Return a stable identifier for the current sync target."""

        payload = json.dumps(
            self.target_payload(), sort_keys=True, separators=(",", ":")
        )
        digest = hashlib.sha1(payload.encode("utf-8")).hexdigest()[:12]  # nosec B324
        album_label = "all"
        if self.albums:
            album_label = "-".join(
                _sanitize_name(name) for name in self.normalized_albums()
            )
            album_label = album_label[:48] or "albums"
        return f"{_sanitize_name(self.library)}-{album_label}-{digest}"

    def state_root(self) -> Path:
        """Return the directory where sync state should be stored."""

        return self.state_dir or self.directory / SYNC_STATE_DIRECTORY

    def state_path(self) -> Path:
        """Return the SQLite path for this sync target."""

        return self.state_root() / f"{self.target_key()}.sqlite3"


@dataclass(slots=True)
class PhotoSyncItem:
    """One file-level action performed or considered by the sync engine."""

    asset_id: str
    resource_key: str
    path: str
    action: str
    reason: str | None = None

    def as_dict(self) -> dict[str, Any]:
        """Return a JSON-friendly item payload."""

        return {
            "asset_id": self.asset_id,
            "resource_key": self.resource_key,
            "path": self.path,
            "action": self.action,
            "reason": self.reason,
        }


@dataclass(slots=True)
class PhotoSyncResult:
    """Summary of one sync run."""

    directory: str
    state_path: str
    library: str
    albums: list[str]
    sync_cursor: str | None = None
    short_circuited: bool = False
    downloaded_count: int = 0
    skipped_count: int = 0
    deleted_count: int = 0
    listed_count: int = 0
    items: list[PhotoSyncItem] = field(default_factory=list)

    exported_count: int = 0

    def as_dict(self) -> dict[str, Any]:
        """Return a JSON-friendly summary payload."""

        return {
            "directory": self.directory,
            "state_path": self.state_path,
            "library": self.library,
            "albums": self.albums,
            "sync_cursor": self.sync_cursor,
            "short_circuited": self.short_circuited,
            "downloaded_count": self.downloaded_count,
            "skipped_count": self.skipped_count,
            "deleted_count": self.deleted_count,
            "listed_count": self.listed_count,
            "exported_count": self.exported_count,
            "items": [item.as_dict() for item in self.items],
        }


def watch_photo_sync(
    service: Any,
    options: PhotoSyncOptions,
    *,
    interval_seconds: int,
    iterations: int | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> Iterator[PhotoSyncResult]:
    """Yield repeated sync runs for the given sync target."""

    if interval_seconds < 1:
        raise PhotosServiceException("--interval must be at least 1 second.")
    if iterations is not None and iterations < 1:
        raise PhotosServiceException("--iterations must be at least 1.")

    completed = 0
    while iterations is None or completed < iterations:
        yield run_photo_sync(service, options)
        completed += 1
        if iterations is not None and completed >= iterations:
            return
        sleep_fn(interval_seconds)


def _validate_latest(options: PhotoSyncOptions) -> None:
    if options.latest is None:
        return
    if (
        not isinstance(options.latest, int)
        or isinstance(options.latest, bool)
        or options.latest < 1
    ):
        raise PhotosServiceException("--latest must be a positive asset count.")
    if options.until_found is not None:
        raise PhotosServiceException("--latest conflicts with --until-found.")


def _destination_roots(options: PhotoSyncOptions) -> DestinationRoots:
    return DestinationRoots.from_paths(
        options.directory,
        options.state_root(),
        (options.video_root, options.screenshot_root, options.live_photo_root),
    )


def _validate_selection(options: PhotoSyncOptions) -> None:
    _validate_latest(options)
    if options.videos_only and options.skip_videos:
        raise PhotosServiceException("--videos-only conflicts with --skip-videos.")
    if options.selection_payload() and (
        options.auto_delete or options.keep_icloud_recent_days is not None
    ):
        raise PhotosServiceException(
            "Custom Photos selections and routes cannot use automatic deletion."
        )
    if options.xmp_only and (
        options.set_exif_datetime
        or options.resume
        or options.until_found is not None
        or options.size != "original"
        or options.align_raw != "as-is"
    ):
        raise PhotosServiceException(
            "--xmp-only requires original names and cannot edit, "
            "resume or stop at existing media."
        )
    lower, upper = _date_bound_utc(options.since), _date_bound_utc(options.until)
    if lower and upper and lower >= upper:
        raise PhotosServiceException("--since must precede --until.")
    for route in (
        options.video_directory,
        options.screenshot_directory,
        options.live_photo_directory,
    ):
        if route and (
            _safe_relative_folder(route) != route
            or SYNC_STATE_DIRECTORY in _path_key(route).split("/")
        ):
            raise PhotosServiceException(
                "Photos routes must be safe relative subdirectories."
            )


def validate_photo_sync_options(options: PhotoSyncOptions) -> None:
    """Validate mutually exclusive settings before service access."""
    if any((options.video_root, options.screenshot_root, options.live_photo_root)):
        _destination_roots(options)
    _validate_selection(options)
    if options.auto_delete and options.keep_icloud_recent_days is not None:
        raise PhotosServiceException(
            "--auto-delete cannot be combined with --keep-icloud-recent-days."
        )
    if options.size not in PRIMARY_SYNC_VERSIONS:
        raise PhotosServiceException(
            f"Unsupported photo size '{options.size}'. Choose from: "
            "original, medium, thumb."
        )
    if options.live_photo_size not in LIVE_PHOTO_SYNC_VERSIONS:
        raise PhotosServiceException(
            "Unsupported live photo size "
            f"'{options.live_photo_size}'. Choose from: original, medium, thumb."
        )
    if options.align_raw not in {"as-is", "original", "alternative"}:
        raise PhotosServiceException(
            "Unsupported RAW alignment "
            f"'{options.align_raw}'. Choose from: as-is, original, alternative."
        )
    if options.auto_delete and options.until_found is not None:
        raise PhotosServiceException(
            "--auto-delete cannot be combined with --until-found."
        )
    if options.until_found is not None and options.until_found < 1:
        raise PhotosServiceException("--until-found must be at least 1.")
    if options.recent is not None and options.recent < 1:
        raise PhotosServiceException("--recent must be at least 1 day.")
    if (
        options.keep_icloud_recent_days is not None
        and options.keep_icloud_recent_days < 0
    ):
        raise PhotosServiceException("--keep-icloud-recent-days must be at least 0.")
    if options.keep_icloud_recent_days is not None and options.until_found is not None:
        raise PhotosServiceException(
            "--keep-icloud-recent-days cannot be combined with --until-found."
        )


def run_photo_sync(  # noqa: S3776
    service: Any, options: PhotoSyncOptions
) -> PhotoSyncResult:
    """Synchronize selected photo resources into a local output directory."""

    validate_photo_sync_options(options)
    options = replace(
        options,
        video_root=options.video_root.resolve() if options.video_root else None,
        screenshot_root=options.screenshot_root.resolve()
        if options.screenshot_root
        else None,
        live_photo_root=options.live_photo_root.resolve()
        if options.live_photo_root
        else None,
    )
    destinations = _destination_roots(options)
    preview = options.dry_run or options.only_print_filenames
    params = getattr(service, "params", {})
    dsid = params.get("dsid")
    owner = hashlib.sha256(str(dsid).encode()).hexdigest() if dsid else None
    if owner is None and (
        options.auto_delete or options.keep_icloud_recent_days is not None
    ):
        raise PhotosServiceException(
            "Automatic deletion requires an identified account."
        )
    new_parents = _missing_parents(options.directory)
    result = PhotoSyncResult(
        directory=str(options.directory),
        state_path=str(options.state_path()),
        library=options.library,
        albums=list(options.normalized_albums()),
    )

    scope = json.dumps([str(options.state_path().resolve()), owner])
    with ExitStack() as stack:
        claims = _open_destination_claims(stack, destinations, preview=preview)
        registry = claims.registries[destinations.main]
        state = stack.enter_context(
            create_photo_sync_state(
                options.state_path(),
                ephemeral=preview and not options.state_path().exists(),
                preview=preview,
            )
        )
        if not state.bind_owner(owner):
            raise PhotosServiceException("Photo sync state belongs to another account.")
        selected_library = _resolve_library(service, options.library)
        current_cursor = _sync_cursor(selected_library, service)
        result.sync_cursor = current_cursor
        sync_complete = True
        tracked_resources = list(state.iter_resources())
        tracked_paths = {
            _path_key(entry.relative_path): (entry.asset_id, entry.resource_key)
            for entry in tracked_resources
        }
        if (
            not options.selection_payload()
            and options.until_found is None
            and _can_short_circuit(
                state=state,
                directory=options.directory,
                current_cursor=current_cursor,
                auto_delete=options.auto_delete,
                dry_run=options.dry_run,
                only_print_filenames=options.only_print_filenames,
                xmp_sidecar=options.xmp_sidecar,
                set_exif_datetime=options.set_exif_datetime,
                keep_icloud_recent_days=options.keep_icloud_recent_days,
            )
        ):
            result.short_circuited = True
            return result

        # Invalidate previous completion before any work that can fail or exit early.
        if not preview:
            state.set_sync_cursor(None)
        present_assets: set[str] = set()
        reserved_paths: set[str] = set()
        consecutive_seen = 0
        cutoff = None
        if options.recent is not None:
            cutoff = datetime.now(timezone.utc) - timedelta(days=options.recent)
        now_local = datetime.now().astimezone()
        # Evaluate retention eligibility for previews without executing deletion.
        retention_check_options: PhotoSyncOptions = replace(
            options, dry_run=False, only_print_filenames=False
        )

        incomplete: list[str] = []
        assets = _iter_sync_assets(service, selected_library, options, incomplete)
        # Remote retention acts inside the loop. Validate the entire listing first.
        if options.keep_icloud_recent_days is not None:
            assets = iter(list(assets))
        lower, upper = _date_bound_utc(options.since), _date_bound_utc(options.until)
        if options.latest is not None:
            selected, latest_complete = _select_latest_assets(
                assets,
                options,
                result,
                ordered=_uses_added_feed(selected_library, options),
                lower=lower,
                upper=upper,
                cutoff=cutoff,
            )
            assets = iter(selected)
            sync_complete = sync_complete and latest_complete
        for asset in assets:
            present_assets.add(asset.id)
            reason = _asset_selection_reason(asset, options, lower, upper, cutoff)
            if reason == "excluded":
                continue
            if reason is not None:
                _record_skip(result, asset.id, "asset", asset.filename, reason)
                sync_complete = False
                consecutive_seen = 0
                continue
            if options.xmp_only:
                _export_sidecar(asset, options, result, reserved_paths, destinations)
                continue
            refreshes_before = getattr(asset, "_download_refreshes", 0)
            resources = _select_resources(asset, options)
            if not resources:
                if not _intentionally_excluded(asset, options):
                    consecutive_seen = 0
                    _record_skip(
                        result,
                        asset.id,
                        "asset",
                        asset.filename,
                        "missing-resource-metadata",
                    )
                    sync_complete = False
                continue
            selection_complete = _complete_selection(asset, resources, options)
            if not selection_complete:
                sync_complete = False
            asset_ready_for_delete = not incomplete
            asset_confirmed_local = False
            asset_paths: list[str] = []
            confirmed: list[SyncedPhotoResource] = []
            current_resources = 0
            for resource_key, resource in resources:
                manifest = state.get_resource(asset.id, resource_key)
                relative_path = (
                    manifest.relative_path
                    if manifest is not None
                    else _routed_path(asset, resource, resource_key, options)
                )
                try:
                    target_path = _destination_target(destinations, relative_path)
                except PhotosServiceException as exc:
                    _LOGGER.warning(
                        "Skipping resource with unsafe path '%s' under '%s': %s",
                        relative_path,
                        options.directory,
                        exc,
                    )
                    result.items.append(
                        PhotoSyncItem(
                            asset_id=asset.id,
                            resource_key=resource_key,
                            path=relative_path,
                            action="skipped",
                            reason="unsafe-path",
                        )
                    )
                    result.skipped_count += 1
                    asset_ready_for_delete = False
                    sync_complete = False
                    continue
                data: bytes | Generator[bytes] | None = None
                claimant = _claimant(scope, asset.id, resource_key)
                current = (
                    manifest is not None
                    and _is_current_file(target_path, manifest, resource, relative_path)
                    and manifest.edited == options.set_exif_datetime
                    and (
                        (
                            options.keep_icloud_recent_days is None
                            and not Path(relative_path).is_absolute()
                        )
                        or claims.verified(claimant, target_path, manifest)
                    )
                )
                if (
                    current
                    and manifest is not None
                    and not manifest.checksum
                    and not preview
                ):
                    data = _download_source(asset, resource_key, options)
                    if data is None or not _valid_download(data, resource):
                        _record_skip(
                            result,
                            asset.id,
                            resource_key,
                            relative_path,
                            "unverified-remote-revision",
                        )
                        sync_complete = False
                        asset_ready_for_delete = False
                        continue
                    if isinstance(data, bytes):
                        revision = hashlib.sha256(data).hexdigest()
                    else:
                        # An unversioned change needs a fresh transfer for publication.
                        revision = _stream_digest(data)
                        data = None
                    current = revision == (
                        manifest.source_digest
                        or (manifest.local_digest if not manifest.edited else None)
                    )
                if current and manifest is not None:
                    result.items.append(
                        PhotoSyncItem(
                            asset_id=asset.id,
                            resource_key=resource_key,
                            path=relative_path,
                            action="skipped",
                            reason="conditional-on-remote-revision"
                            if preview and not manifest.checksum
                            else "already-current",
                        )
                    )
                    result.skipped_count += 1
                    asset_confirmed_local = True
                    confirmed.append(manifest)
                    reserved_paths.add(_path_key(relative_path))
                    asset_paths.append(relative_path)
                    if not _try_local_metadata(
                        asset,
                        resource,
                        resource_key,
                        target_path,
                        options,
                        result,
                        relative_path,
                    ):
                        sync_complete = False
                        asset_ready_for_delete = False
                        continue
                    if not preview or manifest.checksum:
                        current_resources += 1
                    continue

                if manifest is not None and target_path.exists():
                    asset_ready_for_delete = False
                # Never replace an occupied path, including a locally edited file.
                relative_path = _unique_relative_path(
                    candidate=relative_path,
                    asset_id=asset.id,
                    resource_key=resource_key,
                    reserved_paths=reserved_paths,
                    tracked_paths=tracked_paths,
                    directory=destinations.main,
                    path_available=partial(claims.available, claimant=claimant),
                )
                target_path = _destination_target(destinations, relative_path)
                reserved_paths.add(_path_key(relative_path))
                asset_paths.append(relative_path)
                action = "listed" if options.only_print_filenames else "downloaded"
                if options.dry_run:
                    action = "listed"
                if options.only_print_filenames or options.dry_run:
                    result.items.append(
                        PhotoSyncItem(
                            asset_id=asset.id,
                            resource_key=resource_key,
                            path=relative_path,
                            action=action,
                            reason="dry-run" if options.dry_run else "print-only",
                        )
                    )
                    result.listed_count += 1
                    continue

                if data is None:
                    data = _download_source(asset, resource_key, options)
                if data is None or not _valid_download(data, resource):
                    sync_complete = False
                    asset_ready_for_delete = False
                    result.items.append(
                        PhotoSyncItem(
                            asset_id=asset.id,
                            resource_key=resource_key,
                            path=relative_path,
                            action="skipped",
                            reason="missing-download-data"
                            if data is None
                            else "invalid-download-size",
                        )
                    )
                    result.skipped_count += 1
                    continue
                try:
                    digest, edited, identity, source_digest = _atomic_write_bytes(
                        target_path,
                        data,
                        exif_date=_asset_datetime(asset, "asset_date")
                        if options.set_exif_datetime
                        else None,
                    )
                except OSError:
                    sync_complete = False
                    asset_ready_for_delete = False
                    result.items.append(
                        PhotoSyncItem(
                            asset.id,
                            resource_key,
                            relative_path,
                            "skipped",
                            "local-write-failed",
                        )
                    )
                    result.skipped_count += 1
                    continue
                entry = SyncedPhotoResource(
                    asset_id=asset.id,
                    resource_key=resource_key,
                    relative_path=relative_path,
                    size=resource.size,
                    checksum=getattr(resource, "checksum", None),
                    downloaded_at=datetime.now(timezone.utc).isoformat(),
                    local_digest=digest,
                    archived=manifest.archived if manifest else False,
                    edited=edited or options.set_exif_datetime,
                )
                entry.file_identity = identity
                entry.source_digest = source_digest
                claims.store(claimant, entry)
                state.upsert_resource(entry)
                confirmed.append(entry)
                result.items.append(
                    PhotoSyncItem(
                        asset_id=asset.id,
                        resource_key=resource_key,
                        path=relative_path,
                        action="downloaded",
                    )
                )
                result.downloaded_count += 1
                asset_confirmed_local = True
                if not _try_local_metadata(
                    asset,
                    resource,
                    resource_key,
                    target_path,
                    options,
                    result,
                    relative_path,
                ):
                    sync_complete = False
                    asset_ready_for_delete = False

            if getattr(asset, "_download_refreshes", 0) != refreshes_before:
                # A refreshed download can expose companion renditions that
                # were absent from this pass's selection; defer remote deletion
                # and keep the pass incomplete so a later run cannot
                # short-circuit before confirming the refreshed selection.
                asset_ready_for_delete = False
                sync_complete = False
                state.set_sync_cursor(None)
            complete_original = _archival_selection(asset, resources, options)
            if (
                options.keep_icloud_recent_days is not None
                and not options.only_print_filenames
            ):
                if not complete_original or not asset_ready_for_delete:
                    result.items.append(
                        PhotoSyncItem(
                            asset.id,
                            "remote",
                            asset.filename,
                            "skipped",
                            "unverified-originals",
                        )
                    )
                    result.skipped_count += 1
                elif _asset_datetime(asset, "asset_date") is None:
                    result.items.append(
                        PhotoSyncItem(
                            asset.id,
                            "remote",
                            asset.filename,
                            "skipped",
                            "unknown-capture-date",
                        )
                    )
                    result.skipped_count += 1
            if _should_delete_remote_asset(
                asset=asset,
                options=retention_check_options,
                asset_ready_for_delete=asset_ready_for_delete and complete_original,
                asset_confirmed_local=asset_confirmed_local or preview,
                now_local=now_local,
            ):
                if preview:
                    if not options.only_print_filenames:
                        result.items.append(
                            PhotoSyncItem(
                                asset.id,
                                "remote",
                                asset_paths[0],
                                "would-delete",
                                "conditional-on-verified-originals",
                            )
                        )
                        result.listed_count += 1
                elif options.xmp_sidecar and any(
                    not verified_xmp_sidecar(
                        options.directory / entry.relative_path,
                        getattr(asset, "_asset_record", None),
                    )
                    for entry in confirmed
                    if not entry.resource_key.endswith("_video")
                ):
                    sync_complete = False
                    _record_skip(
                        result, asset.id, "remote", asset.filename, "unverified-xmp"
                    )
                elif _protect_archive(
                    options.directory,
                    state,
                    registry,
                    scope,
                    confirmed,
                    len(resources),
                    new_parents,
                ):
                    sync_complete = False
                    if (
                        getattr(asset, "_download_refreshes", 0) == refreshes_before
                        and asset.delete()
                    ):
                        result.items.append(
                            PhotoSyncItem(
                                asset.id,
                                "remote",
                                asset_paths[0],
                                "deleted",
                                "keep-icloud-recent-days",
                            )
                        )
                        result.deleted_count += 1
                else:
                    sync_complete = False
                    _record_skip(
                        result,
                        asset.id,
                        "remote",
                        asset.filename,
                        "unverified-originals",
                    )
            if options.until_found is not None:
                if (
                    selection_complete
                    and current_resources == len(resources)
                    and getattr(asset, "_download_refreshes", 0) == refreshes_before
                ):
                    consecutive_seen += 1
                else:
                    consecutive_seen = 0
                if consecutive_seen >= options.until_found:
                    sync_complete = False
                    break

        for name in incomplete:
            sync_complete = False
            _record_skip(result, "", "album", name, "incomplete-album-scan")
        if sync_complete and _sync_cursor(selected_library, service) != current_cursor:
            sync_complete = False
        if (
            options.auto_delete
            and sync_complete
            and not options.only_print_filenames
            and options.library == "root"
            and not options.albums
            and options.recent is None
        ):
            for stale in tracked_resources:
                if stale.asset_id in present_assets:
                    continue
                if getattr(selected_library, "confirms_asset_removed", lambda _: False)(
                    stale.asset_id
                ):
                    _cleanup_stale(options, state, registry, scope, stale, result)

        if (
            sync_complete
            and not preview
            and options.until_found is None
            and options.latest is None
            and not options.xmp_only
        ):
            state.set_sync_cursor(current_cursor)

    return result


def _resolve_library(service: Any, library_key: str) -> Any:
    libraries = getattr(service, "libraries", {})
    if not isinstance(libraries, dict):
        raise PhotosServiceException(
            "Photos service does not expose syncable libraries."
        )
    library = libraries.get(library_key)
    if library is None:
        raise PhotosServiceException(f"No photo library matched '{library_key}'.")
    if library_key == "shared" or getattr(library, "scope", None) == "shared-stream":
        raise PhotosServiceException(
            legacy_shared_stream_unsupported_message(library_key)
        )
    return library


def _sync_cursor(library: Any, service: Any) -> str | None:
    if hasattr(library, "sync_cursor"):
        # A long-lived library caches its token. Refresh it for each sync pass.
        if hasattr(library, "current_sync_token"):
            library.current_sync_token = None
        return cast(str, library.sync_cursor())
    if hasattr(service, "sync_cursor"):
        return cast(str, service.sync_cursor())
    return None


def _can_short_circuit(  # noqa: S3776
    *,
    state: PhotoSyncState,
    directory: Path,
    current_cursor: str | None,
    auto_delete: bool,
    dry_run: bool,
    only_print_filenames: bool,
    xmp_sidecar: bool,
    set_exif_datetime: bool,
    keep_icloud_recent_days: int | None,
) -> bool:
    if (
        auto_delete
        or dry_run
        or only_print_filenames
        or xmp_sidecar
        or set_exif_datetime
        or keep_icloud_recent_days is not None
    ):
        return False
    if current_cursor is None or state.get_sync_cursor() != current_cursor:
        return False
    if state.resource_count() == 0:
        return False
    for entry in state.iter_resources():
        try:
            path = _safe_target_path(directory, entry.relative_path)
        except PhotosServiceException:
            return False
        if entry.edited or not _verified_file(path, entry):
            return False
    return True


def _scan_album(album: Any, incomplete: list[str] | None) -> Iterator[Any]:
    """Check each album before cross-album deduplication can hide a short scan."""
    count = 0
    for asset in album.photos:
        count += 1
        yield asset
    # BasePhotoAlbum.photos yields unique IDs and resets its cached length.
    if incomplete is not None and isinstance(album, Sized) and count != len(album):
        incomplete.append(getattr(album, "name", "All Photos"))


def _iter_sync_assets(  # noqa: S3776
    service: Any,
    library: Any,
    options: PhotoSyncOptions,
    incomplete: list[str] | None = None,
) -> Iterator[Any]:
    seen: set[str] = set()
    album_names = options.normalized_albums()
    if album_names:
        album_container = getattr(library, "albums", getattr(service, "albums", None))
        if album_container is None or not hasattr(album_container, "find"):
            raise PhotosServiceException(
                f"Photo library '{options.library}' does not support album-based sync."
            )
        for album_name in album_names:
            album = album_container.find(album_name)
            if album is None:
                if getattr(library, "scope", None) == "shared-library":
                    raise PhotosServiceException(
                        unsupported_shared_library_album_message(
                            options.library,
                            album_name,
                        )
                    )
                raise PhotosServiceException(
                    f"No album named '{album_name}' was found."
                )
            for asset in _scan_album(album, incomplete):
                if asset.id in seen:
                    continue
                seen.add(asset.id)
                yield asset
        return

    if _uses_added_feed(library, options):
        source = library.recently_added()
    elif getattr(library, "all", None) is not None:
        source = library.all
    else:
        raise PhotosServiceException(
            f"Photo library '{options.library}' does not expose a default asset feed."
        )
    for asset in _scan_album(source, incomplete):
        if asset.id in seen:
            continue
        seen.add(asset.id)
        yield asset


def _uses_added_feed(library: Any, options: PhotoSyncOptions) -> bool:
    return (
        not options.normalized_albums()
        and callable(getattr(library, "recently_added", None))
        and (
            options.recent is not None
            or options.until_found is not None
            or options.latest is not None
        )
    )


def _asset_selection_reason(
    asset: Any,
    options: PhotoSyncOptions,
    lower: datetime | None,
    upper: datetime | None,
    cutoff: datetime | None,
) -> str | None:
    if not _matches_asset(asset, options):
        return "excluded"
    if lower or upper:
        captured = _asset_datetime(asset, "asset_date")
        if captured is None:
            return "unknown-capture-date"
        if (lower and captured < lower) or (upper and captured >= upper):
            return "excluded"
    if cutoff is not None:
        added_at = _asset_datetime(asset, "added_date", "asset_date")
        if added_at is None:
            return "unknown-added-date"
        if added_at < cutoff:
            return "excluded"
    return None


def _eligible_latest_assets(
    assets: Iterable[Any],
    options: PhotoSyncOptions,
    result: PhotoSyncResult,
    lower: datetime | None,
    upper: datetime | None,
    cutoff: datetime | None,
) -> Iterator[Any]:
    for asset in assets:
        if _intentionally_excluded(asset, options):
            continue
        reason = _asset_selection_reason(asset, options, lower, upper, cutoff)
        if reason == "excluded":
            continue
        if reason is not None:
            _record_skip(result, asset.id, "asset", asset.filename, reason)
            continue
        yield asset


def _rank_latest_assets(
    assets: Iterable[Any], result: PhotoSyncResult, cutoff: datetime | None
) -> Iterator[tuple[datetime, str, Any]]:
    for asset in assets:
        added = _asset_datetime(asset, "added_date")
        if added is None:
            _record_skip(
                result, asset.id, "asset", asset.filename, "unknown-added-date"
            )
            continue
        if cutoff is not None and added < cutoff:
            continue
        yield added, asset.id, asset


def _select_latest_assets(
    assets: Iterable[Any],
    options: PhotoSyncOptions,
    result: PhotoSyncResult,
    *,
    ordered: bool,
    lower: datetime | None,
    upper: datetime | None,
    cutoff: datetime | None,
) -> tuple[list[Any], bool]:
    """Limit eligible unique assets, not individual downloaded resources."""
    limit = options.latest
    assert limit is not None
    skipped_before = result.skipped_count
    eligible = _eligible_latest_assets(
        assets, options, result, lower, upper, cutoff if ordered else None
    )
    if ordered:
        # The ADDED index already provides newest-first rank. Do not fetch
        # another asset or page once the requested count is reached.
        selected = [asset for _, asset in zip(range(limit), eligible, strict=False)]
    else:
        # User albums can have arbitrary order; rank their deduplicated union.
        # Keep only the best N candidates and resolve equal timestamps by ID.
        selected = [
            entry[2]
            for entry in nlargest(
                limit,
                _rank_latest_assets(eligible, result, cutoff),
                key=lambda entry: (entry[0], entry[1]),
            )
        ]
    # Only unknown dates produce reported skips during preselection.
    return selected, result.skipped_count == skipped_before


def _matches_asset(asset: Any, options: PhotoSyncOptions) -> bool:
    if options.xmp_only and _intentionally_excluded(asset, options):
        return False
    if options.videos_only and asset.item_type != "movie":
        return False
    if options.skip_screenshots and getattr(asset, "is_screenshot", False):
        return False
    if not options.include_filename and not options.exclude_filename:
        return True
    name = _path_key(asset.filename)
    return (
        not options.include_filename
        or any(
            fnmatchcase(name, _path_key(pattern))
            for pattern in options.include_filename
        )
    ) and not any(
        fnmatchcase(name, _path_key(pattern)) for pattern in options.exclude_filename
    )


def _routed_path(asset: Any, resource: Any, key: str, options: PhotoSyncOptions) -> str:
    route = ""
    root = None
    if key.endswith("_video"):
        route, root = options.live_photo_directory, options.live_photo_root
    elif asset.item_type == "movie":
        route, root = options.video_directory, options.video_root
    elif getattr(asset, "is_screenshot", False):
        route, root = options.screenshot_directory, options.screenshot_root
    if root is not None:
        route = (root / route).as_posix()
    return (
        PurePosixPath(route)
        / _render_relative_path(asset, resource, options.folder_structure)
    ).as_posix()


def _export_sidecar(
    asset: Any,
    options: PhotoSyncOptions,
    result: PhotoSyncResult,
    reserved: set[str],
    destinations: DestinationRoots,
) -> None:
    # Match the extension chosen by the media mapper, even without a CDN URL.
    original = getattr(asset, "resources", {}).get("original") or asset
    relative = _routed_path(asset, original, "original", options)
    name = relative + ".xmp"
    record = getattr(asset, "_asset_record", None)
    if _path_key(name) in reserved:
        _record_skip(result, asset.id, "xmp", name, "path-conflict")
        return
    reserved.add(_path_key(name))
    try:
        path = _destination_target(destinations, relative)
        sidecar = _destination_target(destinations, name)
        if not has_exportable_xmp(record):
            _record_skip(result, asset.id, "xmp", name, "missing-metadata")
            return
        if sidecar.exists():
            reason = (
                "already-current"
                if matches_xmp_export(path, record)
                else "xmp-conflict"
            )
            _record_skip(result, asset.id, "xmp", name, reason)
            return
        if options.dry_run or options.only_print_filenames:
            result.items.append(PhotoSyncItem(asset.id, "xmp", name, "listed"))
            result.listed_count += 1
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        write_xmp_sidecar(path=path, asset_record=record, dry_run=False)
        if not matches_xmp_export(path, record):
            _record_skip(result, asset.id, "xmp", name, "xmp-conflict")
            return
    except (PhotosServiceException, OSError, ValueError, OverflowError):
        _record_skip(result, asset.id, "xmp", name, "xmp-export-failed")
        return
    result.items.append(PhotoSyncItem(asset.id, "xmp", name, "exported"))
    result.exported_count += 1


def _select_resources(
    asset: Any, options: PhotoSyncOptions
) -> list[tuple[str, PhotoResource]]:
    resources = apply_align_raw_policy(
        getattr(asset, "resources", {}), options.align_raw
    )
    if asset.item_type == "movie":
        if options.skip_videos:
            return []
        primary = _resolve_resource(
            resources, [options.size, "original", "medium", "thumb"]
        )
        return [] if primary is None else [primary]

    if getattr(asset, "is_live_photo", False) and options.skip_live_photos:
        return []

    selected: list[tuple[str, PhotoResource]] = []
    primary = _resolve_resource(
        resources, [options.size, "original", "medium", "thumb"]
    )
    if primary is not None:
        selected.append(primary)

    if getattr(asset, "is_live_photo", False) and not options.skip_videos:
        live_key = {
            "original": "original_video",
            "medium": "medium_video",
            "thumb": "thumb_video",
        }[options.live_photo_size]
        live = _resolve_resource(
            resources, [live_key, "original_video", "medium_video", "thumb_video"]
        )
        if live is not None and live[0] not in {entry[0] for entry in selected}:
            selected.append(live)
    return selected


def _resolve_resource(
    resources: dict[str, PhotoResource],
    candidates: Iterable[str],
) -> tuple[str, PhotoResource] | None:
    for candidate in candidates:
        resource = resources.get(candidate)
        if resource is not None and resource.url:
            return getattr(resource, "key", None) or candidate, resource
    return None


def _render_relative_path(
    asset: Any, resource: PhotoResource, folder_structure: str
) -> str:
    filename = _safe_resource_filename(resource)
    if folder_structure == "none":
        return filename
    asset_date = _asset_datetime(asset, "asset_date") or datetime.fromtimestamp(
        0, timezone.utc
    )
    try:
        if "{" in folder_structure:
            folder = folder_structure.format(asset_date)
        else:
            folder = asset_date.strftime(folder_structure)
    except Exception as exc:
        raise PhotosServiceException(
            f"Invalid folder structure format '{folder_structure}'."
        ) from exc
    folder = _safe_relative_folder(folder)
    if not folder:
        return filename
    relative = PurePosixPath(folder) / filename
    return relative.as_posix()


def _unique_relative_path(
    *,
    candidate: str,
    asset_id: str,
    resource_key: str,
    reserved_paths: set[str],
    tracked_paths: dict[str, tuple[str, str]],
    directory: Path | None = None,
    path_available: Callable[[str], bool] | None = None,
) -> str:
    owner = tracked_paths.get(_path_key(candidate))
    if (
        not _occupied(directory, candidate)
        and _path_key(candidate) not in reserved_paths
        and (path_available is None or path_available(candidate))
        and (owner is None or owner == (asset_id, resource_key))
    ):
        return candidate
    path = PurePosixPath(candidate)
    stem = path.stem
    suffix = path.suffix
    parent = path.parent
    discriminator = _sanitize_path_component(asset_id[:8], fallback="asset")
    index = 1
    while True:
        suffix_bits = f"_{discriminator}" if index == 1 else f"_{discriminator}_{index}"
        next_path = (parent / f"{stem}{suffix_bits}{suffix}").as_posix()
        owner = tracked_paths.get(_path_key(next_path))
        if (
            not _occupied(directory, next_path)
            and _path_key(next_path) not in reserved_paths
            and (path_available is None or path_available(next_path))
            and (owner is None or owner == (asset_id, resource_key))
        ):
            return next_path
        index += 1


def _safe_resource_filename(resource: PhotoResource) -> str:
    filename = str(getattr(resource, "filename", "") or "photo")
    filename = PurePosixPath(filename.replace("\\", "/")).name
    return _sanitize_path_component(filename, fallback="photo")


def _safe_relative_folder(folder: str) -> str:
    parts: list[str] = []
    for part in PurePosixPath(folder.replace("\\", "/")).parts:
        if part in {"", ".", "..", "/"}:
            continue
        parts.append(_sanitize_path_component(part, fallback="folder"))
    if not parts:
        return ""
    return PurePosixPath(*parts).as_posix()


def _sanitize_path_component(value: str, *, fallback: str) -> str:
    sanitized = UNSAFE_PATH_COMPONENT_CHARS.sub("-", value).strip()
    if sanitized in {"", ".", ".."}:
        return fallback
    return sanitized


def _safe_target_path(directory: Path, relative_path: str) -> Path:
    base = directory.resolve(strict=False)
    if PurePosixPath(_path_key(relative_path)).parts[:1] == (SYNC_STATE_DIRECTORY,):
        raise PhotosServiceException("Refusing to access internal sync state.")
    target = (base / relative_path).resolve(strict=False)
    try:
        target.relative_to(base)
    except ValueError as exc:
        raise PhotosServiceException(
            f"Refusing to access path outside sync directory: {relative_path}"
        ) from exc
    if target != base / relative_path:
        raise PhotosServiceException(f"Refusing redirected sync path: {relative_path}")
    return target


def _is_current_file(
    path: Path,
    manifest: SyncedPhotoResource | None,
    resource: PhotoResource,
    relative_path: str,
) -> bool:
    if manifest is None:
        return False
    if manifest.relative_path != relative_path:
        return False
    if not _verified_file(path, manifest):
        return False
    return (
        resource.size == manifest.size
        and getattr(resource, "checksum", None) == manifest.checksum
    )


def _occupied(directory: Path | None, relative_path: str) -> bool:
    if directory is None:
        return False
    path = directory / relative_path
    return path.exists() or path.is_symlink()


def _verified_file(path: Path, entry: SyncedPhotoResource) -> bool:
    if not entry.local_digest:
        return False
    try:
        if not path.is_file() or path.is_symlink():
            return False
        before = path.stat()
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
        after = path.stat()
        return (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) == (
            after.st_dev,
            after.st_ino,
            after.st_size,
            after.st_mtime_ns,
        ) and digest.hexdigest() == entry.local_digest
    except OSError:
        return False


def _download_source(
    asset: Any, key: str, options: PhotoSyncOptions
) -> bytes | Generator[bytes] | None:
    if callable(getattr(type(asset), "download_stream", None)):
        directory = (
            options.directory / SYNC_STATE_DIRECTORY / "partials"
            if options.resume
            else None
        )
        return cast(Generator[bytes], asset.download_stream(key, resume_dir=directory))
    return cast(bytes | None, asset.download(version=key))


def _stream_digest(chunks: Generator[bytes], handle: Any = None) -> str:
    digest = hashlib.sha256()
    with closing(chunks):
        for chunk in chunks:
            if handle is not None and handle.write(chunk) != len(chunk):
                raise OSError("Incomplete Photos staging write.")
            digest.update(chunk)
    return digest.hexdigest()


def _atomic_write_bytes(
    path: Path, data: bytes | Generator[bytes], *, exif_date: datetime | None = None
) -> tuple[str, bool, str, str]:
    """Stage bytes and optional metadata, then publish without overwriting."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_path = tempfile.mkstemp(
        prefix=".pyicloud-sync-", suffix=path.suffix, dir=path.parent
    )
    try:
        with os.fdopen(fd, "wb") as handle:
            if isinstance(data, bytes):
                handle.write(data)
                source_digest = hashlib.sha256(data).hexdigest()
            else:
                source_digest = _stream_digest(data, handle)
            handle.flush()
            os.fsync(handle.fileno())
        staged = Path(temp_path)
        if exif_date is not None:
            set_exif_datetime_if_missing(staged, exif_date, strict=True)
        if not staged.stat().st_size:
            raise OSError("Empty staged photo")
        with staged.open("rb") as handle:
            digest = hashlib.sha256()
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
            os.fsync(handle.fileno())
            final_digest = digest.hexdigest()
            edited = final_digest != source_digest
            if edited and exif_date is None:
                raise OSError("Staged photo differs from downloaded bytes")
            try:
                os.link(temp_path, path)
            except OSError as exc:
                if exc.errno in {errno.ENOTSUP, errno.EOPNOTSUPP, errno.EXDEV}:
                    raise PhotosServiceException(
                        "Photo sync requires hard-link support for safe publication."
                    ) from exc
                raise
            # Capture the identity from the open staging inode, not from a
            # destination path that another writer might already have replaced.
            os.unlink(temp_path)
            identity = _stat_identity(os.fstat(handle.fileno()))
        return final_digest, edited, identity, source_digest
    finally:
        if os.path.exists(temp_path):
            os.unlink(temp_path)


def _sanitize_name(value: str) -> str:
    sanitized = re.sub(r"[^A-Za-z0-9._-]+", "-", value).strip("-").lower()
    return sanitized or "target"


def _apply_local_metadata(
    *,
    asset: Any,
    _resource: PhotoResource,
    resource_key: str,
    target_path: Path,
    options: PhotoSyncOptions,
) -> None:
    if options.dry_run or options.only_print_filenames:
        return
    if options.xmp_sidecar and not resource_key.endswith("_video"):
        write_xmp_sidecar(
            path=target_path,
            asset_record=getattr(asset, "_asset_record", None),
            dry_run=options.dry_run,
        )


def _asset_datetime(asset: Any, *attrs: str) -> datetime | None:
    for attr in attrs:
        value = (
            getattr(asset, f"recorded_{attr}")
            if hasattr(asset, f"recorded_{attr}")
            else getattr(asset, attr, None)
        )
        if not isinstance(value, datetime):
            continue
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value
    return None


def _should_delete_remote_asset(
    *,
    asset: Any,
    options: PhotoSyncOptions,
    asset_ready_for_delete: bool,
    asset_confirmed_local: bool,
    now_local: datetime,
) -> bool:
    if options.keep_icloud_recent_days is None:
        return False
    if options.only_print_filenames or options.dry_run:
        return False
    if not asset_ready_for_delete or not asset_confirmed_local:
        return False
    asset_date = _asset_datetime(asset, "asset_date")
    if asset_date is None:
        return False
    age_days = (now_local - asset_date.astimezone(now_local.tzinfo)).days
    return age_days >= options.keep_icloud_recent_days


def _intentionally_excluded(asset: Any, options: PhotoSyncOptions) -> bool:
    return bool(
        (asset.item_type == "movie" and options.skip_videos)
        or (getattr(asset, "is_live_photo", False) and options.skip_live_photos)
    )


def _complete_selection(
    asset: Any, resources: list[tuple[str, PhotoResource]], options: PhotoSyncOptions
) -> bool:
    keys = {key for key, _ in resources}
    wanted = {options.size}
    if options.size == "original" and options.align_raw != "as-is":
        wanted.add("alternative")
    if not keys.intersection(wanted):
        return False
    return (
        not getattr(asset, "is_live_photo", False)
        or options.skip_videos
        or f"{options.live_photo_size}_video" in keys
    )


def _archival_selection(
    asset: Any, resources: list[tuple[str, PhotoResource]], options: PhotoSyncOptions
) -> bool:
    # Alternative originals and adjustment sidecars cannot currently be archived
    # completely by sync. Preserve those assets remotely.
    if (
        options.library != "root"
        or options.set_exif_datetime
        or options.size != "original"
    ):
        return False
    if getattr(asset, "has_unarchived_components", False) or {
        "alternative",
        "sidecar",
    }.intersection(asset.resources):
        return False
    required = {"original"}
    if (
        getattr(asset, "is_live_photo", False)
        or getattr(asset, "has_live_photo_components", False)
        or {
            "original_video",
            "medium_video",
            "thumb_video",
        }.intersection(asset.resources)
    ):
        required.add("original_video")
    return {key for key, _ in resources} == required and all(
        resource.size is not None and resource.size > 0 for _, resource in resources
    )


def _record_skip(
    result: PhotoSyncResult, asset_id: str, resource_key: str, path: str, reason: str
) -> None:
    result.items.append(PhotoSyncItem(asset_id, resource_key, path, "skipped", reason))
    result.skipped_count += 1


def _valid_download(
    data: bytes | Generator[bytes] | None, resource: PhotoResource
) -> bool:
    if isinstance(data, Iterator):
        return True
    return bool(data) and (resource.size is None or len(data or b"") == resource.size)


def _try_local_metadata(
    asset: Any,
    resource: PhotoResource,
    resource_key: str,
    target_path: Path,
    options: PhotoSyncOptions,
    result: PhotoSyncResult,
    relative_path: str,
) -> bool:
    try:
        _apply_local_metadata(
            asset=asset,
            _resource=resource,
            resource_key=resource_key,
            target_path=target_path,
            options=options,
        )
    except OSError:
        _record_skip(
            result, asset.id, resource_key, relative_path, "local-metadata-failed"
        )
        return False
    return True


def _path_key(relative_path: str) -> str:
    """Conservatively reserve case and Unicode aliases on every filesystem."""
    return unicodedata.normalize("NFC", relative_path).casefold()


def _claimant(scope: str, asset_id: str, resource_key: str) -> str:
    return hashlib.sha256(
        json.dumps([scope, asset_id, resource_key]).encode()
    ).hexdigest()


def _file_identity(path: Path) -> str:
    return _stat_identity(path.stat())


def _stat_identity(stat: os.stat_result) -> str:
    birthtime = getattr(stat, "st_birthtime_ns", 0)
    return (
        f"{stat.st_dev}:{stat.st_ino}:{stat.st_size}:"
        f"{stat.st_mtime_ns}:{birthtime}:{stat.st_ctime_ns}"
    )


def _destination_target(destinations: DestinationRoots, locator: str) -> Path:
    root, relative = destinations.location(locator)
    return _safe_target_path(root, relative)


@dataclass(slots=True)
class _DestinationClaims:
    """Keep manifests global to the sync and claims relative to each physical root."""

    roots: DestinationRoots
    registries: dict[Path, PhotoSyncState]

    def available(self, locator: str, claimant: str) -> bool:
        """Check the registry shared by every sync writing to this root."""
        root, relative = self.roots.location(locator)
        return _claim_available(self.registries[root], relative, claimant)

    def store(self, claimant: str, entry: SyncedPhotoResource) -> None:
        """Persist a claim using the root-relative name, not the manifest locator."""
        root, relative = self.roots.location(entry.relative_path)
        _store_claim(
            self.registries[root], claimant, replace(entry, relative_path=relative)
        )

    def verified(self, claimant: str, path: Path, entry: SyncedPhotoResource) -> bool:
        """Verify ownership and content in the registry for the actual destination."""
        root, relative = self.roots.location(entry.relative_path)
        return _owned_verified(
            self.registries[root],
            claimant,
            path,
            replace(entry, relative_path=relative),
        )


def _open_destination_claims(
    stack: ExitStack, destinations: DestinationRoots, *, preview: bool
) -> _DestinationClaims:
    # Validate all destinations before creating any and acquire every writer lock
    # before opening the manifest or any registry.
    roots = destinations.ordered()
    for root in roots:
        destinations.registry_path(root)
    if not preview:
        for root in roots:
            root.mkdir(parents=True, exist_ok=True)
            stack.enter_context(lock_photo_destination(root))
    registries = {}
    for root in roots:
        path = destinations.registry_path(root)
        registries[root] = stack.enter_context(
            create_photo_sync_state(
                path, ephemeral=preview and not path.exists(), preview=preview
            )
        )
    return _DestinationClaims(destinations, registries)


def _claim_available(
    registry: PhotoSyncState, relative_path: str, claimant: str
) -> bool:
    claim = registry.get_resource(_path_key(relative_path), "path")
    return claim is None or claim.checksum == claimant


def _store_claim(
    registry: PhotoSyncState, claimant: str, entry: SyncedPhotoResource
) -> None:
    # The shared registry uses canonical paths as keys and a hashed manifest,
    # account, asset and resource identity as the owner. Archive flags are sticky.
    registry.upsert_resource(
        replace(
            entry,
            asset_id=_path_key(entry.relative_path),
            resource_key="path",
            checksum=claimant,
        )
    )


def _owned_verified(
    registry: PhotoSyncState, claimant: str, path: Path, entry: SyncedPhotoResource
) -> bool:
    claim = registry.get_resource(_path_key(entry.relative_path), "path")
    if (
        claim is None
        or claim.checksum != claimant
        or claim.local_digest != entry.local_digest
        or not claim.file_identity
    ):
        return False
    try:
        return (
            _file_identity(path) == claim.file_identity
            and _verified_file(path, entry)
            and _file_identity(path) == claim.file_identity
        )
    except OSError:
        return False


def _cleanup_stale(
    options: PhotoSyncOptions,
    state: PhotoSyncState,
    registry: PhotoSyncState,
    scope: str,
    stale: SyncedPhotoResource,
    result: PhotoSyncResult,
) -> None:
    try:
        path = _safe_target_path(options.directory, stale.relative_path)
    except PhotosServiceException:
        _record_skip(
            result,
            stale.asset_id,
            stale.resource_key,
            stale.relative_path,
            "unsafe-path",
        )
        return
    claim = registry.get_resource(_path_key(stale.relative_path), "path")
    claimant = _claimant(scope, stale.asset_id, stale.resource_key)
    if (
        stale.archived
        or not stale.local_digest
        or claim is None
        or claim.archived
        or claim.checksum != claimant
    ):
        return
    exists = path.exists()
    if exists and not _owned_verified(registry, claimant, path, stale):
        return
    if options.dry_run:
        result.items.append(
            PhotoSyncItem(
                stale.asset_id,
                stale.resource_key,
                stale.relative_path,
                "would-delete",
                "auto-delete",
            )
        )
        result.listed_count += 1
        return
    if exists and not _quarantine_remove(path, stale, claim):
        _record_skip(
            result,
            stale.asset_id,
            stale.resource_key,
            stale.relative_path,
            "local-cleanup-failed",
        )
        return
    state.delete_resource(stale.asset_id, stale.resource_key)
    registry.delete_resource(_path_key(stale.relative_path), "path")
    result.items.append(
        PhotoSyncItem(
            stale.asset_id,
            stale.resource_key,
            stale.relative_path,
            "deleted",
            "auto-delete",
        )
    )
    result.deleted_count += 1


def _quarantine_remove(
    path: Path, entry: SyncedPhotoResource, claim: SyncedPhotoResource
) -> bool:
    """Detach the name, then verify the exact file before removing it.

    A concurrently replaced file is restored without overwriting a new arrival.
    If restoration fails, the quarantine file is retained for manual recovery.
    """
    try:
        fd, name = tempfile.mkstemp(prefix=".pyicloud-quarantine-", dir=path.parent)
        os.close(fd)
    except OSError:
        return False
    quarantine = Path(name)
    try:
        os.replace(path, quarantine)
    except OSError:
        try:
            quarantine.unlink()
        except OSError as exc:
            _LOGGER.warning(
                "Unable to remove empty quarantine '%s': %s", quarantine, exc
            )
        return False
    try:
        # Rename may change ctime, but not device, inode, size or mtime.
        if _file_identity(quarantine).rsplit(":", 1)[0] == (
            claim.file_identity or ""
        ).rsplit(":", 1)[0] and _verified_file(quarantine, entry):
            quarantine.unlink()
            return True
    except OSError:
        pass
    try:
        os.link(quarantine, path, follow_symlinks=False)
        quarantine.unlink()
    except OSError as exc:
        _LOGGER.warning("Preserved photo in quarantine '%s': %s", quarantine, exc)
    return False


def _missing_parents(directory: Path) -> set[Path]:
    """Record parent directories that must be flushed if newly created."""
    parent = directory.resolve()
    parents: set[Path] = set()
    while not parent.exists():
        parent = parent.parent
        parents.add(parent)
    return parents


def _protect_archive(
    directory: Path,
    state: PhotoSyncState,
    registry: PhotoSyncState,
    scope: str,
    entries: list[SyncedPhotoResource],
    expected: int,
    new_parents: set[Path],
) -> bool:
    if len(entries) != expected or not all(
        entry.size is not None
        and not entry.edited
        and _owned_verified(
            registry,
            _claimant(scope, entry.asset_id, entry.resource_key),
            _safe_target_path(directory, entry.relative_path),
            entry,
        )
        for entry in entries
    ):
        return False
    for entry in entries:
        protected: SyncedPhotoResource = replace(entry, archived=True)
        _store_claim(
            registry, _claimant(scope, entry.asset_id, entry.resource_key), protected
        )
        state.upsert_resource(protected)
    return _durable_archive(directory, entries, new_parents) and all(
        _owned_verified(
            registry,
            _claimant(scope, entry.asset_id, entry.resource_key),
            _safe_target_path(directory, entry.relative_path),
            entry,
        )
        for entry in entries
    )


def _durable_archive(
    directory: Path, entries: list[SyncedPhotoResource], new_parents: set[Path]
) -> bool:
    """Flush the archive bytes, registry and containing directory entries."""
    base = directory.resolve()
    parents = new_parents | {base, base.parent, base / SYNC_STATE_DIRECTORY}
    try:
        for entry in entries:
            path = _safe_target_path(base, entry.relative_path)
            with path.open("rb") as handle:
                os.fsync(handle.fileno())
            parent = path.parent
            while parent != base:
                parents.add(parent)
                parent = parent.parent
        # Flush children before their parents.
        for parent in sorted(parents, key=lambda path: len(path.parts), reverse=True):
            fd = os.open(parent, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
    except OSError:
        return False
    return True
