"""Tests for the Photos sync engine and state backend."""

# pylint: disable=protected-access

from __future__ import annotations

import base64
from collections.abc import Generator, Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import errno
import os
from pathlib import Path, PureWindowsPath
import sqlite3
import stat
import struct
import tempfile
from typing import Any, cast
from unittest.mock import patch

import pytest

from pyicloud.common.cloudkit import CKRecord
from pyicloud.services.photos import (
    PhotoAsset,
    PhotoResource,
    PhotosService,
    PhotosServiceException,
    PhotoSyncOptions,
    run_photo_sync,
    watch_photo_sync,
)
from pyicloud.services.photos import materialize as materialize_module
from pyicloud.services.photos import sync as sync_module
from pyicloud.services.photos._destinations import DestinationRoots
from pyicloud.services.photos.constants import DirectionEnum, ListTypeEnum
from pyicloud.services.photos.state import (
    MemoryPhotoSyncState,
    SQLitePhotoSyncState,
    SyncedPhotoResource,
    create_photo_sync_state,
    lock_photo_destination,
)

TEST_BASE = Path(tempfile.gettempdir()) / "python-test-results"
TEST_BASE.mkdir(parents=True, exist_ok=True)
MINIMAL_JPEG = base64.b64decode(
    "/9j/4AAQSkZJRgABAQAAAQABAAD/2wBDAAgGBgcGBQgHBwcJCQgKDBQNDAsLDBkSEw8U"
    "HRofHh0aHBwgJC4nICIsIxwcKDcpLDAxNDQ0Hyc5PTgyPC4zNDL/2wBDAQkJCQwLDBgN"
    "DRgyIRwhMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIy"
    "MjIyMjL/wAARCAABAAEDASIAAhEBAxEB/8QAHwAAAQUBAQEBAQEAAAAAAAAAAAECAwQF"
    "BgcICQoL/8QAtRAAAgEDAwIEAwUFBAQAAAF9AQIDAAQRBRIhMUEGE1FhByJxFDKBkaEI"
    "I0KxwRVS0fAkM2JyggkKFhcYGRolJicoKSo0NTY3ODk6Q0RFRkdISUpTVFVWV1hZWmNk"
    "ZWZnaGlqc3R1dnd4eXqDhIWGh4iJipKTlJWWl5iZmqKjpKWmp6ipqrKztLW2t7i5usLD"
    "xMXGx8jJytLT1NXW19jZ2uHi4+Tl5ufo6erx8vP09fb3+Pn6/8QAHwEAAwEBAQEBAQEB"
    "AQAAAAAAAAECAwQFBgcICQoL/8QAtREAAgECBAQDBAcFBAQAAQJ3AAECAxEEBSExBhJB"
    "UQdhcRMiMoEIFEKRobHBCSMzUvAVYnLRChYkNOEl8RcYGRomJygpKjU2Nzg5OkNERUZH"
    "SElKU1RVVldYWVpjZGVmZ2hpanN0dXZ3eHl6goOEhYaHiImKkpOUlZaXmJmaoqOkpaan"
    "qKmqsrO0tba3uLm6wsPExcbHyMnK0tPU1dbX2Nna4uPk5ebn6Onq8vP09fb3+Pn6/9oA"
    "DAMBAAIRAxEAPwD3+iiigD//2Q=="
)


def _stream_data(
    key: str | bytes = "original", *, resume_dir: Path | None = None
) -> Generator[bytes]:
    """Mock a complete resource transfer in two chunks."""
    del resume_dir
    payload = key if isinstance(key, bytes) else b"data"
    yield payload[:2]
    yield payload[2:]


class DummyAlbumContainer(list["DummyAlbum"]):
    """Album container fixture for sync tests."""

    def find(self, name: str | None) -> DummyAlbum | None:
        """Return the album matching the given name, or None."""
        if name is None:
            return None
        for album in self:
            if album.name == name:
                return album
        return None


class DummyAlbum:
    """Album fixture for sync tests."""

    def __init__(self, name: str, assets: list[DummyAsset]) -> None:
        self.name = name
        self.fullname = f"/{name}"
        self._assets = assets

    @property
    def photos(self) -> Iterator[DummyAsset]:
        """Yield this album's assets."""
        return iter(self._assets)


class DummyLibrary:
    """Library fixture for sync tests."""

    def __init__(self, album: DummyAlbum, *, cursor: str) -> None:
        self.all = album
        self.albums = DummyAlbumContainer([album])
        self._cursor = cursor

    def sync_cursor(self) -> str:
        """Return the library's sync cursor."""
        return self._cursor

    def confirms_asset_removed(self, asset_id: str) -> bool:
        """Treat the fixture inventory as an authoritative source of removals."""
        return all(asset.id != asset_id for asset in self.all.photos)

    def recently_added(self) -> DummyAlbum:
        """Return every photo in the library."""
        return self.all


class DummyService:
    """Minimal service surface consumed by the sync engine."""

    def __init__(self, album: DummyAlbum, *, cursor: str) -> None:
        self.all = album
        self.albums = DummyAlbumContainer([album])
        self.libraries = {"root": DummyLibrary(album, cursor=cursor)}
        self.params = {"dsid": "test-account"}
        self._cursor = cursor

    def sync_cursor(self) -> str:
        """Return the service's sync cursor."""
        return self._cursor


class DummyAsset:
    """Photo asset fixture for sync-engine tests."""

    def __init__(
        self,
        asset_id: str,
        filename: str,
        *,
        item_type: str = "image",
        is_live_photo: bool = False,
        added_days_ago: int = 0,
        asset_date: datetime | None = None,
        added_date: datetime | None = None,
        resources: dict[str, PhotoResource] | None = None,
        asset_record: dict[str, Any] | None = None,
        payloads: dict[str, bytes] | None = None,
    ) -> None:
        self.id = asset_id
        self.filename = filename
        self.item_type = item_type
        self.is_live_photo = is_live_photo
        resolved_asset_date = asset_date
        if resolved_asset_date is None:
            resolved_asset_date = datetime.now(timezone.utc) - timedelta(
                days=added_days_ago
            )
        self.asset_date: datetime | None = resolved_asset_date
        self.added_date: datetime | None = (
            added_date if added_date is not None else resolved_asset_date
        )
        self.downloaded_versions: list[str] = []
        self.deleted = False
        self._asset_record = asset_record or {"fields": {"assetDate": {"value": 0}}}
        self._payloads = payloads or {}
        self.resources = (
            resources
            if resources is not None
            else {
                "original": PhotoResource(
                    key="original",
                    filename=filename,
                    url=f"https://example.com/{asset_id}/original",
                    size=len(
                        self._payloads.get("original", f"{asset_id}:original".encode())
                    ),
                    type="public.jpeg",
                    checksum=f"checksum-{asset_id}",
                )
            }
        )

    def download(self, version: str = "original", **kwargs: Any) -> bytes:
        """Record the download and return the requested version's payload."""
        _ = kwargs
        self.downloaded_versions.append(version)
        return self._payloads.get(version, f"{self.id}:{version}".encode())

    def delete(self) -> bool:
        """Mark the asset as deleted and confirm success."""
        self.deleted = True
        return True


def test_sqlite_photo_sync_state_round_trip() -> None:
    """The SQLite sync state should persist manifest rows and sync cursors."""

    temp_dir = Path(tempfile.mkdtemp(prefix="photos-sync-state-", dir=TEST_BASE))
    try:
        db_path = temp_dir / "photos-sync.sqlite3"
        with SQLitePhotoSyncState(db_path) as state:
            state.set_sync_cursor("cursor-1")
            state.upsert_resource(
                resource=SyncedPhotoResource(
                    asset_id="asset-1",
                    resource_key="original",
                    relative_path="2026/04/photo.jpg",
                    size=42,
                    checksum="checksum-1",
                    downloaded_at="2026-04-01T00:00:00+00:00",
                )
            )
            row = state.get_resource("asset-1", "original")

        assert row is not None
        assert row.relative_path == "2026/04/photo.jpg"
        assert row.checksum == "checksum-1"

        with SQLitePhotoSyncState(db_path) as state:
            assert state.get_sync_cursor() == "cursor-1"
            assert state.resource_count() == 1
    finally:
        for path in sorted(temp_dir.rglob("*"), reverse=True):
            if path.is_file():
                path.unlink()
            elif path.is_dir():
                path.rmdir()
        temp_dir.rmdir()


def test_create_photo_sync_state_selects_expected_backend() -> None:
    """Sync runs should choose ephemeral or SQLite state through the factory."""

    db_path = TEST_BASE / "photos-sync-factory.sqlite3"

    assert isinstance(create_photo_sync_state(db_path), SQLitePhotoSyncState)
    assert isinstance(
        create_photo_sync_state(db_path, ephemeral=True),
        MemoryPhotoSyncState,
    )


def test_run_photo_sync_downloads_and_persists_manifest() -> None:
    """A sync run should write files, manifest entries, and the latest cursor."""

    asset = DummyAsset("asset-1", "photo.jpg")
    service = DummyService(DummyAlbum("All Photos", [asset]), cursor="cursor-1")

    temp_dir = Path(tempfile.mkdtemp(prefix="photos-sync-run-", dir=TEST_BASE))
    try:
        output_dir = temp_dir / "output"
        state_dir = temp_dir / "state"
        result = run_photo_sync(
            service,
            PhotoSyncOptions(directory=output_dir, state_dir=state_dir),
        )

        assert result.downloaded_count == 1
        assert (output_dir / "photo.jpg").read_bytes() == b"asset-1:original"
        with SQLitePhotoSyncState(Path(result.state_path)) as state:
            manifest = state.get_resource("asset-1", "original")
            assert manifest is not None
            assert manifest.relative_path == "photo.jpg"
            assert state.get_sync_cursor() == "cursor-1"
    finally:
        for path in sorted(temp_dir.rglob("*"), reverse=True):
            if path.is_file():
                path.unlink()
            elif path.is_dir():
                path.rmdir()
        temp_dir.rmdir()


def test_run_photo_sync_sanitizes_remote_filenames() -> None:
    """Remote filenames must not escape the configured output directory."""

    asset = DummyAsset("asset-escape", "../escape.jpg")
    service = DummyService(DummyAlbum("All Photos", [asset]), cursor="cursor-escape")

    temp_dir = Path(tempfile.mkdtemp(prefix="photos-sync-escape-", dir=TEST_BASE))
    try:
        output_dir = temp_dir / "output"
        state_dir = temp_dir / "state"
        result = run_photo_sync(
            service,
            PhotoSyncOptions(directory=output_dir, state_dir=state_dir),
        )

        assert result.downloaded_count == 1
        assert (output_dir / "escape.jpg").read_bytes() == b"asset-escape:original"
        assert not (temp_dir / "escape.jpg").exists()
        with SQLitePhotoSyncState(Path(result.state_path)) as state:
            manifest = state.get_resource("asset-escape", "original")
            assert manifest is not None
            assert manifest.relative_path == "escape.jpg"
    finally:
        for path in sorted(temp_dir.rglob("*"), reverse=True):
            if path.is_file():
                path.unlink()
            elif path.is_dir():
                path.rmdir()
        temp_dir.rmdir()


def test_run_photo_sync_sanitizes_folder_structure_paths() -> None:
    """Folder structure output should stay under the configured directory."""

    asset = DummyAsset(
        "asset-folder-escape",
        "photo.jpg",
        asset_date=datetime(2026, 4, 21, tzinfo=timezone.utc),
    )
    service = DummyService(
        DummyAlbum("All Photos", [asset]), cursor="cursor-folder-escape"
    )

    temp_dir = Path(
        tempfile.mkdtemp(prefix="photos-sync-folder-escape-", dir=TEST_BASE)
    )
    try:
        output_dir = temp_dir / "output"
        state_dir = temp_dir / "state"
        result = run_photo_sync(
            service,
            PhotoSyncOptions(
                directory=output_dir,
                state_dir=state_dir,
                folder_structure="../{:%Y}/../../nested",
            ),
        )

        assert result.downloaded_count == 1
        assert (output_dir / "2026" / "nested" / "photo.jpg").exists()
        assert not (temp_dir / "nested" / "photo.jpg").exists()
        with SQLitePhotoSyncState(Path(result.state_path)) as state:
            manifest = state.get_resource("asset-folder-escape", "original")
            assert manifest is not None
            assert manifest.relative_path == "2026/nested/photo.jpg"
    finally:
        for path in sorted(temp_dir.rglob("*"), reverse=True):
            if path.is_file():
                path.unlink()
            elif path.is_dir():
                path.rmdir()
        temp_dir.rmdir()


def test_run_photo_sync_auto_delete_removes_stale_files() -> None:
    """Auto-delete should remove previously tracked files absent from the latest run."""

    first_service = DummyService(
        DummyAlbum("All Photos", [DummyAsset("asset-1", "old.jpg")]),
        cursor="cursor-1",
    )
    second_service = DummyService(
        DummyAlbum("All Photos", [DummyAsset("asset-2", "new.jpg")]),
        cursor="cursor-2",
    )

    temp_dir = Path(tempfile.mkdtemp(prefix="photos-sync-delete-", dir=TEST_BASE))
    try:
        output_dir = temp_dir / "output"
        state_dir = temp_dir / "state"
        run_photo_sync(
            first_service,
            PhotoSyncOptions(directory=output_dir, state_dir=state_dir),
        )
        result = run_photo_sync(
            second_service,
            PhotoSyncOptions(
                directory=output_dir,
                state_dir=state_dir,
                auto_delete=True,
            ),
        )

        assert result.deleted_count == 1
        assert not (output_dir / "old.jpg").exists()
        assert (output_dir / "new.jpg").exists()
    finally:
        for path in sorted(temp_dir.rglob("*"), reverse=True):
            if path.is_file():
                path.unlink()
            elif path.is_dir():
                path.rmdir()
        temp_dir.rmdir()


def test_run_photo_sync_auto_delete_ignores_unsafe_stale_paths() -> None:
    """Auto-delete must not remove paths outside the configured output directory."""

    service = DummyService(DummyAlbum("All Photos", []), cursor="cursor-clean")

    temp_dir = Path(
        tempfile.mkdtemp(prefix="photos-sync-unsafe-delete-", dir=TEST_BASE)
    )
    try:
        output_dir = temp_dir / "output"
        state_dir = temp_dir / "state"
        output_dir.mkdir()
        outside_path = temp_dir / "outside.jpg"
        outside_path.write_bytes(b"keep")

        options = PhotoSyncOptions(directory=output_dir, state_dir=state_dir)
        with SQLitePhotoSyncState(options.state_path()) as state:
            state.upsert_resource(
                SyncedPhotoResource(
                    asset_id="asset-stale",
                    resource_key="original",
                    relative_path="../outside.jpg",
                    size=None,
                    checksum=None,
                    downloaded_at="2026-04-21T00:00:00+00:00",
                )
            )

        result = run_photo_sync(
            service,
            PhotoSyncOptions(
                directory=output_dir,
                state_dir=state_dir,
                auto_delete=True,
            ),
        )

        assert outside_path.read_bytes() == b"keep"
        assert result.deleted_count == 0
        assert result.skipped_count == 1
        assert result.items[0].reason == "unsafe-path"
        with SQLitePhotoSyncState(Path(result.state_path)) as state:
            assert state.get_resource("asset-stale", "original") is not None
    finally:
        for path in sorted(temp_dir.rglob("*"), reverse=True):
            if path.is_file():
                path.unlink()
            elif path.is_dir():
                path.rmdir()
        temp_dir.rmdir()


def test_run_photo_sync_skips_resource_when_safe_target_path_rejects() -> None:
    """Unexpected path validation failures should skip the resource and continue."""

    service = DummyService(
        DummyAlbum(
            "All Photos",
            [
                DummyAsset("asset-unsafe", "unsafe.jpg"),
                DummyAsset("asset-safe", "safe.jpg"),
            ],
        ),
        cursor="cursor-path-validation",
    )

    temp_dir = Path(tempfile.mkdtemp(prefix="photos-sync-path-reject-", dir=TEST_BASE))
    try:
        output_dir = temp_dir / "output"
        state_dir = temp_dir / "state"
        original_safe_target_path = sync_module._safe_target_path

        def reject_one_path(directory: Path, relative_path: str) -> Path:
            if relative_path == "unsafe.jpg":
                raise PhotosServiceException("unsafe test path")
            return original_safe_target_path(directory, relative_path)

        with patch(
            "pyicloud.services.photos.sync._safe_target_path",
            side_effect=reject_one_path,
        ):
            result = run_photo_sync(
                service,
                PhotoSyncOptions(directory=output_dir, state_dir=state_dir),
            )

        assert result.skipped_count == 1
        assert result.downloaded_count == 1
        assert any(item.reason == "unsafe-path" for item in result.items)
        assert not (output_dir / "unsafe.jpg").exists()
        assert (output_dir / "safe.jpg").exists()
        with SQLitePhotoSyncState(Path(result.state_path)) as state:
            assert state.get_sync_cursor() is None
            assert state.get_resource("asset-unsafe", "original") is None
            assert state.get_resource("asset-safe", "original") is not None
    finally:
        for path in sorted(temp_dir.rglob("*"), reverse=True):
            if path.is_file():
                path.unlink()
            elif path.is_dir():
                path.rmdir()
        temp_dir.rmdir()


def test_run_photo_sync_auto_delete_continues_when_unlink_fails() -> None:
    """Auto-delete should skip locked files without corrupting sync state."""

    first_service = DummyService(
        DummyAlbum(
            "All Photos",
            [
                DummyAsset("asset-old-1", "old-1.jpg"),
                DummyAsset("asset-old-2", "old-2.jpg"),
            ],
        ),
        cursor="cursor-1",
    )
    second_service = DummyService(
        DummyAlbum("All Photos", [DummyAsset("asset-new", "new.jpg")]),
        cursor="cursor-2",
    )

    temp_dir = Path(tempfile.mkdtemp(prefix="photos-sync-delete-error-", dir=TEST_BASE))
    try:
        output_dir = temp_dir / "output"
        state_dir = temp_dir / "state"
        run_photo_sync(
            first_service,
            PhotoSyncOptions(directory=output_dir, state_dir=state_dir),
        )

        original_replace = os.replace

        def flaky_replace(source: Path, destination: Path) -> None:
            if source.name == "old-1.jpg":
                raise OSError("locked")
            original_replace(source, destination)

        with patch(
            "pyicloud.services.photos.sync.os.replace", side_effect=flaky_replace
        ):
            result = run_photo_sync(
                second_service,
                PhotoSyncOptions(
                    directory=output_dir,
                    state_dir=state_dir,
                    auto_delete=True,
                ),
            )

        assert result.deleted_count == 1
        assert (output_dir / "old-1.jpg").exists()
        assert not (output_dir / "old-2.jpg").exists()
        with SQLitePhotoSyncState(Path(result.state_path)) as state:
            assert state.get_resource("asset-old-1", "original") is not None
            assert state.get_resource("asset-old-2", "original") is None
    finally:
        for path in sorted(temp_dir.rglob("*"), reverse=True):
            if path.is_file():
                path.unlink()
            elif path.is_dir():
                path.rmdir()
        temp_dir.rmdir()


def test_run_photo_sync_dry_run_does_not_create_state() -> None:
    """Preview-only sync runs should avoid creating output directories or state."""

    service = DummyService(
        DummyAlbum("All Photos", [DummyAsset("asset-1", "preview.jpg")]),
        cursor="cursor-preview",
    )

    temp_dir = Path(tempfile.mkdtemp(prefix="photos-sync-preview-", dir=TEST_BASE))
    try:
        output_dir = temp_dir / "output"
        state_dir = temp_dir / "state"
        result = run_photo_sync(
            service,
            PhotoSyncOptions(directory=output_dir, state_dir=state_dir, dry_run=True),
        )

        assert result.listed_count == 1
        assert not output_dir.exists()
        assert not (output_dir / "preview.jpg").exists()
        assert not Path(result.state_path).exists()
    finally:
        for path in sorted(temp_dir.rglob("*"), reverse=True):
            if path.is_file():
                path.unlink()
            elif path.is_dir():
                path.rmdir()
        temp_dir.rmdir()


def test_run_photo_sync_only_print_does_not_create_output_or_state() -> None:
    """Filename-only previews should leave the filesystem untouched."""

    service = DummyService(
        DummyAlbum("All Photos", [DummyAsset("asset-1", "preview.jpg")]),
        cursor="cursor-print-preview",
    )

    temp_dir = Path(
        tempfile.mkdtemp(prefix="photos-sync-print-preview-", dir=TEST_BASE)
    )
    try:
        output_dir = temp_dir / "output"
        state_dir = temp_dir / "state"
        result = run_photo_sync(
            service,
            PhotoSyncOptions(
                directory=output_dir,
                state_dir=state_dir,
                only_print_filenames=True,
            ),
        )

        assert result.listed_count == 1
        assert not output_dir.exists()
        assert not Path(result.state_path).exists()
    finally:
        for path in sorted(temp_dir.rglob("*"), reverse=True):
            if path.is_file():
                path.unlink()
            elif path.is_dir():
                path.rmdir()
        temp_dir.rmdir()


@pytest.fixture(name="populated_preview_destination")
def fixture_populated_preview_destination() -> Iterator[tuple[Path, DummyService]]:
    """Create an existing archive and manifest for preview regression tests."""
    destination = Path(tempfile.mkdtemp(prefix="photos-preview-", dir=TEST_BASE))
    try:
        service = DummyService(
            DummyAlbum("All Photos", [DummyAsset("a", "a.jpg")]),
            cursor="cursor",
        )
        run_photo_sync(service, PhotoSyncOptions(directory=destination))
        yield destination, service
    finally:
        for path in sorted(destination.rglob("*"), reverse=True):
            if path.is_file():
                path.unlink()
            elif path.is_dir():
                path.rmdir()
        destination.rmdir()


def test_preview_rejects_pending_wal(
    populated_preview_destination: tuple[Path, DummyService],
) -> None:
    """Preview cannot modify an active writer's SQLite WAL or shared memory."""
    destination, service = populated_preview_destination
    options = PhotoSyncOptions(directory=destination, dry_run=True)
    with SQLitePhotoSyncState(options.state_path()) as writer:
        writer.set_sync_cursor("new")
        with pytest.raises(PhotosServiceException, match="pending WAL"):
            run_photo_sync(service, options)
        assert writer.get_sync_cursor() == "new"


def test_preview_rejects_changed_snapshot(
    populated_preview_destination: tuple[Path, DummyService],
) -> None:
    """Discard an immutable snapshot when the underlying state changes."""
    destination, service = populated_preview_destination
    with (
        patch.object(
            SQLitePhotoSyncState, "_preview_signature", side_effect=[(1,), (2,)]
        ),
        pytest.raises(PhotosServiceException, match="changed during preview"),
    ):
        run_photo_sync(service, PhotoSyncOptions(directory=destination, dry_run=True))


@pytest.mark.parametrize("mode", ["dry_run", "only_print_filenames"])
def test_populated_preview_preserves_destination(
    populated_preview_destination: tuple[Path, DummyService], mode: str
) -> None:
    """A preview of an existing destination leaves every file unchanged."""
    destination, _ = populated_preview_destination
    service = DummyService(
        DummyAlbum("All Photos", [DummyAsset("a", "a.jpg")]),
        cursor="2",
    )
    before = {
        path.relative_to(destination): path.read_bytes()
        for path in destination.rglob("*")
        if path.is_file()
    }
    run_photo_sync(
        service,
        PhotoSyncOptions(
            directory=destination,
            dry_run=mode == "dry_run",
            only_print_filenames=mode == "only_print_filenames",
        ),
    )
    after = {
        path.relative_to(destination): path.read_bytes()
        for path in destination.rglob("*")
        if path.is_file()
    }
    assert before == after


def test_run_photo_sync_rejects_remote_delete_with_until_found() -> None:
    """Remote deletion must not combine with partial until-found scans."""

    service = DummyService(
        DummyAlbum("All Photos", [DummyAsset("asset-1", "photo.jpg")]),
        cursor="cursor-until-delete",
    )

    options = PhotoSyncOptions(
        directory=Path("/tmp/unused"),
        keep_icloud_recent_days=0,
        until_found=1,
    )

    with pytest.raises(
        PhotosServiceException,
        match="--keep-icloud-recent-days cannot be combined with --until-found",
    ):
        run_photo_sync(service, options)


def test_run_photo_sync_live_photos_respect_video_flags() -> None:
    """Live photo sync should fetch both resources unless video
    downloads are skipped."""

    live_asset = DummyAsset(
        "asset-live",
        "live.jpg",
        is_live_photo=True,
        resources={
            "original": PhotoResource(
                key="original",
                filename="live.jpg",
                url="https://example.com/live/original",
                size=len(b"asset-live:original"),
                type="public.jpeg",
            ),
            "original_video": PhotoResource(
                key="original_video",
                filename="live.mov",
                url="https://example.com/live/video",
                size=len(b"asset-live:original_video"),
                type="com.apple.quicktime-movie",
            ),
        },
    )
    service = DummyService(DummyAlbum("All Photos", [live_asset]), cursor="cursor-live")

    temp_dir = Path(tempfile.mkdtemp(prefix="photos-sync-live-", dir=TEST_BASE))
    try:
        output_dir = temp_dir / "output"
        state_dir = temp_dir / "state"
        first = run_photo_sync(
            service,
            PhotoSyncOptions(directory=output_dir, state_dir=state_dir),
        )
        second = run_photo_sync(
            service,
            PhotoSyncOptions(
                directory=Path(temp_dir) / "skip-output",
                state_dir=Path(temp_dir) / "skip-state",
                skip_videos=True,
            ),
        )

        assert first.downloaded_count == 2
        assert any(item.path.endswith("live.mov") for item in first.items)
        assert second.downloaded_count == 1
        assert all(not item.path.endswith("live.mov") for item in second.items)
    finally:
        for path in sorted(temp_dir.rglob("*"), reverse=True):
            if path.is_file():
                path.unlink()
            elif path.is_dir():
                path.rmdir()
        temp_dir.rmdir()


def test_watch_photo_sync_repeats_runs_and_sleeps_between_iterations() -> None:
    """Watch mode should rerun sync and sleep only between completed iterations."""

    asset = DummyAsset("asset-1", "watch.jpg")
    service = DummyService(DummyAlbum("All Photos", [asset]), cursor="cursor-watch")
    slept: list[float] = []

    temp_dir = Path(tempfile.mkdtemp(prefix="photos-watch-run-", dir=TEST_BASE))
    try:
        output_dir = temp_dir / "output"
        state_dir = temp_dir / "state"
        results = list(
            watch_photo_sync(
                service,
                PhotoSyncOptions(directory=output_dir, state_dir=state_dir),
                interval_seconds=7,
                iterations=2,
                sleep_fn=slept.append,
            )
        )

        assert len(results) == 2
        assert results[0].downloaded_count == 1
        assert results[0].short_circuited is False
        assert results[1].downloaded_count == 0
        assert results[1].short_circuited is True
        assert slept == [7]
    finally:
        for path in sorted(temp_dir.rglob("*"), reverse=True):
            if path.is_file():
                path.unlink()
            elif path.is_dir():
                path.rmdir()
        temp_dir.rmdir()


def test_run_photo_sync_short_circuit_validates_tracked_file_size() -> None:
    """A matching cursor should not hide a truncated tracked local file."""

    payload = b"complete-image-bytes"
    asset = DummyAsset(
        "asset-sized",
        "photo.jpg",
        payloads={"original": payload},
        resources={
            "original": PhotoResource(
                key="original",
                filename="photo.jpg",
                url="https://example.com/sized/original",
                size=len(payload),
                type="public.jpeg",
            )
        },
    )
    service = DummyService(DummyAlbum("All Photos", [asset]), cursor="cursor-sized")

    temp_dir = Path(tempfile.mkdtemp(prefix="photos-sync-sized-", dir=TEST_BASE))
    try:
        output_dir = temp_dir / "output"
        state_dir = temp_dir / "state"
        first = run_photo_sync(
            service,
            PhotoSyncOptions(directory=output_dir, state_dir=state_dir),
        )
        (output_dir / "photo.jpg").write_bytes(b"bad")
        second = run_photo_sync(
            service,
            PhotoSyncOptions(directory=output_dir, state_dir=state_dir),
        )

        assert first.downloaded_count == 1
        assert second.short_circuited is False
        assert second.downloaded_count == 1
        assert (output_dir / "photo.jpg").read_bytes() == b"bad"
        assert (output_dir / second.items[0].path).read_bytes() == payload
    finally:
        for path in sorted(temp_dir.rglob("*"), reverse=True):
            if path.is_file():
                path.unlink()
            elif path.is_dir():
                path.rmdir()
        temp_dir.rmdir()


def test_run_photo_sync_align_raw_prefers_requested_representation() -> None:
    """RAW alignment should swap original and alternative resources when requested."""

    raw_asset = DummyAsset(
        "asset-raw",
        "IMG_0001.JPG",
        resources={
            "original": PhotoResource(
                key="original",
                filename="IMG_0001.JPG",
                url="https://example.com/raw/jpeg",
                size=len(b"asset-raw:original"),
                type="public.jpeg",
            ),
            "alternative": PhotoResource(
                key="alternative",
                filename="IMG_0001.CR2",
                url="https://example.com/raw/cr2",
                size=len(b"asset-raw:alternative"),
                type="com.canon.cr2-raw-image",
            ),
        },
    )
    service = DummyService(DummyAlbum("All Photos", [raw_asset]), cursor="cursor-raw")

    temp_dir = Path(tempfile.mkdtemp(prefix="photos-sync-raw-", dir=TEST_BASE))
    try:
        output_dir = temp_dir / "output"
        state_dir = temp_dir / "state"
        default_result = run_photo_sync(
            service,
            PhotoSyncOptions(directory=output_dir, state_dir=state_dir),
        )
        raw_result = run_photo_sync(
            service,
            PhotoSyncOptions(
                directory=temp_dir / "raw-output",
                state_dir=temp_dir / "raw-state",
                align_raw="original",
            ),
        )

        assert default_result.downloaded_count == 1
        assert raw_result.downloaded_count == 1
        assert (output_dir / "IMG_0001.JPG").exists()
        assert (temp_dir / "raw-output" / "IMG_0001.CR2").exists()
        assert raw_asset.downloaded_versions == ["original", "alternative"]
    finally:
        for path in sorted(temp_dir.rglob("*"), reverse=True):
            if path.is_file():
                path.unlink()
            elif path.is_dir():
                path.rmdir()
        temp_dir.rmdir()


def test_run_photo_sync_writes_xmp_sidecar() -> None:
    """XMP sidecar export should write metadata next to downloaded photo files."""

    asset = DummyAsset(
        "asset-xmp",
        "photo.jpg",
        asset_record={
            "fields": {
                "captionEnc": {"value": "VGl0bGUgSGVyZQ=="},
                "assetDate": {"value": 1711929600000},
                "isFavorite": {"value": 1},
            }
        },
    )
    service = DummyService(DummyAlbum("All Photos", [asset]), cursor="cursor-xmp")

    temp_dir = Path(tempfile.mkdtemp(prefix="photos-sync-xmp-", dir=TEST_BASE))
    try:
        output_dir = temp_dir / "output"
        state_dir = temp_dir / "state"
        run_photo_sync(
            service,
            PhotoSyncOptions(
                directory=output_dir,
                state_dir=state_dir,
                xmp_sidecar=True,
            ),
        )

        sidecar_path = output_dir / "photo.jpg.xmp"
        assert sidecar_path.exists()
        xml_text = sidecar_path.read_text(encoding="utf-8")
        assert "Title Here" in xml_text
        assert "pyicloud photos-cloudkit" in xml_text
    finally:
        for path in sorted(temp_dir.rglob("*"), reverse=True):
            if path.is_file():
                path.unlink()
            elif path.is_dir():
                path.rmdir()
        temp_dir.rmdir()


def test_run_photo_sync_sets_exif_datetime_for_jpegs_without_exif() -> None:
    """EXIF datetime export should populate empty JPEG timestamps."""

    asset = DummyAsset(
        "asset-exif",
        "photo.jpg",
        asset_date=datetime(2026, 4, 21, tzinfo=timezone.utc),
        payloads={"original": MINIMAL_JPEG},
    )
    service = DummyService(DummyAlbum("All Photos", [asset]), cursor="cursor-exif")

    temp_dir = Path(tempfile.mkdtemp(prefix="photos-sync-exif-", dir=TEST_BASE))
    try:
        output_dir = temp_dir / "output"
        state_dir = temp_dir / "state"
        run_photo_sync(
            service,
            PhotoSyncOptions(
                directory=output_dir,
                state_dir=state_dir,
                set_exif_datetime=True,
            ),
        )

        downloaded = output_dir / "photo.jpg"
        contents = downloaded.read_bytes()
        assert b"Exif\x00\x00" in contents
        assert b"DateTimeOriginal" not in contents
        assert b"2026:" in contents
    finally:
        for path in sorted(temp_dir.rglob("*"), reverse=True):
            if path.is_file():
                path.unlink()
            elif path.is_dir():
                path.rmdir()
        temp_dir.rmdir()


def test_set_exif_datetime_preserves_asset_wall_clock_timezone() -> None:
    """EXIF insertion should not convert asset timestamps to the local timezone."""

    temp_dir = Path(tempfile.mkdtemp(prefix="photos-sync-exif-tz-", dir=TEST_BASE))
    try:
        path = temp_dir / "photo.jpg"
        path.write_bytes(MINIMAL_JPEG)
        taken_at = datetime(
            2026,
            1,
            1,
            23,
            30,
            tzinfo=timezone(timedelta(hours=-5)),
        )

        materialize_module.set_exif_datetime_if_missing(path, taken_at)

        assert b"2026:01:01 23:30:00" in path.read_bytes()
    finally:
        for path in sorted(temp_dir.rglob("*"), reverse=True):
            if path.is_file():
                path.unlink()
            elif path.is_dir():
                path.rmdir()
        temp_dir.rmdir()


def test_jpeg_has_exif_datetime_reads_big_endian_ifd_offsets() -> None:
    """Big-endian EXIF payloads should be inspected without inserting duplicates."""

    timestamp = b"2026:04:21 12:34:56\x00"
    tiff = (
        b"MM"
        + struct.pack(">H", 42)
        + struct.pack(">I", 8)
        + struct.pack(">H", 1)
        + struct.pack(">HHII", 0x0132, 2, len(timestamp), 26)
        + struct.pack(">I", 0)
        + timestamp
    )
    payload = b"Exif\x00\x00" + tiff
    segment = b"\xff\xe1" + struct.pack(">H", len(payload) + 2) + payload
    jpeg_bytes = b"\xff\xd8" + segment + b"\xff\xd9"

    assert materialize_module._jpeg_has_exif_datetime(jpeg_bytes) is True


def test_apply_local_metadata_skips_mutations_for_preview_modes() -> None:
    """Dry-run and filename-only previews must not mutate existing local files."""

    asset = DummyAsset("asset-preview", "photo.jpg")
    for options in (
        PhotoSyncOptions(
            directory=Path("/tmp"),
            dry_run=True,
            set_exif_datetime=True,
            xmp_sidecar=True,
        ),
        PhotoSyncOptions(
            directory=Path("/tmp"),
            only_print_filenames=True,
            set_exif_datetime=True,
            xmp_sidecar=True,
        ),
    ):
        with (
            patch(
                "pyicloud.services.photos.sync.set_exif_datetime_if_missing"
            ) as set_exif,
            patch("pyicloud.services.photos.sync.write_xmp_sidecar") as xmp,
        ):
            sync_module._apply_local_metadata(
                asset=asset,
                _resource=asset.resources["original"],
                resource_key="original",
                target_path=Path("/tmp/photo.jpg"),
                options=options,
            )

        set_exif.assert_not_called()
        xmp.assert_not_called()


def test_run_photo_sync_keep_icloud_recent_days_deletes_old_remote_assets() -> None:
    """Old assets should be deleted remotely once they are confirmed locally."""

    old_asset = DummyAsset("asset-old", "old.jpg", added_days_ago=10)
    service = DummyService(DummyAlbum("All Photos", [old_asset]), cursor="cursor-keep")

    temp_dir = Path(tempfile.mkdtemp(prefix="photos-sync-keep-", dir=TEST_BASE))
    try:
        output_dir = temp_dir / "output"
        state_dir = temp_dir / "state"
        result = run_photo_sync(
            service,
            PhotoSyncOptions(
                directory=output_dir,
                state_dir=state_dir,
                keep_icloud_recent_days=0,
            ),
        )

        assert old_asset.deleted is True
        assert result.deleted_count == 1
        assert any(item.reason == "keep-icloud-recent-days" for item in result.items)
    finally:
        for path in sorted(temp_dir.rglob("*"), reverse=True):
            if path.is_file():
                path.unlink()
            elif path.is_dir():
                path.rmdir()
        temp_dir.rmdir()


class _RefreshingAsset(DummyAsset):
    """Asset whose first download exposes a refreshed Live Photo companion."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._download_refreshes = 0
        self._refreshed = False

    def download(self, version: str = "original", **kwargs: Any) -> bytes:
        data = super().download(version, **kwargs)
        if not self._refreshed:
            self._refreshed = True
            self._download_refreshes += 1
            self.resources["original_video"] = PhotoResource(
                key="original_video",
                filename=self.filename,
                url="https://example.com/asset-old/video",
                size=len(b"video"),
                type="com.apple.quicktime-movie",
            )
        return data


def test_run_photo_sync_defers_deletion_when_download_refreshes() -> None:
    """A refreshed companion must be confirmed locally before remote deletion."""

    asset = _RefreshingAsset(
        "asset-old",
        "old.jpg",
        added_days_ago=10,
        is_live_photo=True,
        payloads={"original_video": b"video"},
    )
    service = DummyService(DummyAlbum("All Photos", [asset]), cursor="cursor-refresh")
    temp_dir = Path(tempfile.mkdtemp(prefix="photos-sync-refresh-", dir=TEST_BASE))
    try:
        output_dir = temp_dir / "output"
        state_dir = temp_dir / "state"
        options = PhotoSyncOptions(
            directory=output_dir,
            state_dir=state_dir,
            keep_icloud_recent_days=0,
        )
        first = run_photo_sync(service, options)
        assert first.downloaded_count == 1
        assert asset._download_refreshes == 1
        assert asset.deleted is False
        assert first.deleted_count == 0

        # Next pass sees the refreshed companion and confirms both locally.
        second = run_photo_sync(service, options)
        assert second.downloaded_count == 1
        assert asset.downloaded_versions == ["original", "original_video"]
        assert asset.deleted is True
        assert second.deleted_count == 1
    finally:
        for path in sorted(temp_dir.rglob("*"), reverse=True):
            if path.is_file():
                path.unlink()
            elif path.is_dir():
                path.rmdir()
        temp_dir.rmdir()


def test_run_photo_sync_invalidates_cursor_when_download_refreshes() -> None:
    """A refresh-expanded pass must not allow the next default run to short-circuit."""

    asset = _RefreshingAsset(
        "asset-refresh-cursor",
        "live.jpg",
        is_live_photo=True,
        payloads={"original_video": b"video"},
    )
    service = DummyService(
        DummyAlbum("All Photos", [asset]), cursor="cursor-refresh-default"
    )
    temp_dir = Path(
        tempfile.mkdtemp(prefix="photos-sync-refresh-cursor-", dir=TEST_BASE)
    )
    try:
        output_dir = temp_dir / "output"
        state_dir = temp_dir / "state"
        options = PhotoSyncOptions(directory=output_dir, state_dir=state_dir)

        first = run_photo_sync(service, options)
        assert first.downloaded_count == 1
        assert first.short_circuited is False
        assert asset._download_refreshes == 1
        with create_photo_sync_state(options.state_path()) as state:
            assert state.get_sync_cursor() is None

        second = run_photo_sync(service, options)
        assert second.short_circuited is False
        assert second.downloaded_count == 1
        assert asset.downloaded_versions == ["original", "original_video"]
        with create_photo_sync_state(options.state_path()) as state:
            assert state.get_sync_cursor() == "cursor-refresh-default"

        third = run_photo_sync(service, options)
        assert third.short_circuited is True
    finally:
        for path in sorted(temp_dir.rglob("*"), reverse=True):
            if path.is_file():
                path.unlink()
            elif path.is_dir():
                path.rmdir()
        temp_dir.rmdir()


def test_run_photo_sync_recent_uses_asset_date_when_added_date_missing() -> None:
    """Recent filtering should fall back to asset_date when added_date is missing."""

    recent_asset = DummyAsset(
        "asset-recent",
        "recent.jpg",
        asset_date=datetime.now(timezone.utc) - timedelta(hours=1),
        added_date=None,
    )
    old_asset = DummyAsset(
        "asset-old",
        "old.jpg",
        asset_date=datetime.now(timezone.utc) - timedelta(days=10),
        added_date=None,
    )
    recent_asset.added_date = None
    old_asset.added_date = None
    service = DummyService(
        DummyAlbum("All Photos", [recent_asset, old_asset]),
        cursor="cursor-recent-fallback",
    )

    temp_dir = Path(tempfile.mkdtemp(prefix="photos-sync-recent-", dir=TEST_BASE))
    try:
        output_dir = temp_dir / "output"
        state_dir = temp_dir / "state"
        result = run_photo_sync(
            service,
            PhotoSyncOptions(directory=output_dir, state_dir=state_dir, recent=1),
        )

        assert result.downloaded_count == 1
        assert (output_dir / "recent.jpg").exists()
        assert not (output_dir / "old.jpg").exists()
    finally:
        for path in sorted(temp_dir.rglob("*"), reverse=True):
            if path.is_file():
                path.unlink()
            elif path.is_dir():
                path.rmdir()
        temp_dir.rmdir()


def test_run_photo_sync_keep_icloud_recent_days_skips_assets_without_asset_date() -> (
    None
):
    """Remote deletion should not run when asset_date is missing."""

    undated_asset = DummyAsset("asset-undated", "undated.jpg")
    undated_asset.asset_date = None
    service = DummyService(DummyAlbum("All Photos", [undated_asset]), cursor="cursor")

    temp_dir = Path(tempfile.mkdtemp(prefix="photos-sync-undated-", dir=TEST_BASE))
    try:
        output_dir = temp_dir / "output"
        state_dir = temp_dir / "state"
        result = run_photo_sync(
            service,
            PhotoSyncOptions(
                directory=output_dir,
                state_dir=state_dir,
                keep_icloud_recent_days=0,
            ),
        )

        assert undated_asset.deleted is False
        assert result.deleted_count == 0
    finally:
        for path in sorted(temp_dir.rglob("*"), reverse=True):
            if path.is_file():
                path.unlink()
            elif path.is_dir():
                path.rmdir()
        temp_dir.rmdir()


@contextmanager
def _review_temp() -> Generator[Path, None, None]:
    folder = Path(tempfile.mkdtemp(prefix="photos-review-", dir=TEST_BASE))
    try:
        yield folder
    finally:
        for path in sorted(folder.rglob("*"), reverse=True):
            if path.is_symlink() or path.is_file():
                path.unlink()
            elif path.is_dir():
                path.rmdir()
        folder.rmdir()


def _sync_case(
    directory: Path, assets: list[Any], cursor: str = "cursor", **settings: Any
) -> Any:
    service = DummyService(DummyAlbum("All Photos", assets), cursor=cursor)
    return run_photo_sync(service, PhotoSyncOptions(directory=directory, **settings))


@pytest.mark.parametrize("days", [0, 365])
@pytest.mark.parametrize("dry_run", [True, False])
def test_conflicting_deletion_policies(days: int, dry_run: bool) -> None:
    """Reject both deletion modes before disk creation."""
    with _review_temp() as folder:
        destination = Path(folder) / "output"
        with pytest.raises(PhotosServiceException, match="cannot be combined"):
            _sync_case(
                destination,
                [],
                auto_delete=True,
                keep_icloud_recent_days=days,
                dry_run=dry_run,
            )
        assert not destination.exists()


@pytest.mark.parametrize("payload", [b"", b"x", b"01234567890"])
def test_invalid_download_keeps_remote(payload: bytes) -> None:
    """Incorrect sizes cannot publish a file or authorize retention."""
    with _review_temp() as folder:
        destination = Path(folder)
        asset = DummyAsset("a", "a.jpg", payloads={"original": payload})
        asset.resources["original"].size = 10
        result = _sync_case(destination, [asset], keep_icloud_recent_days=0)
        assert not asset.deleted
        assert result.downloaded_count == 0
        assert not (destination / "a.jpg").exists()
        with SQLitePhotoSyncState(Path(result.state_path)) as state:
            assert state.resource_count() == 0
            assert state.get_sync_cursor() is None


def test_unknown_size_blocks_retention() -> None:
    """Missing size allows export but cannot establish a full original."""
    with _review_temp() as folder:
        asset = DummyAsset("a", "a.jpg")
        asset.resources["original"].size = None
        result = _sync_case(Path(folder), [asset], keep_icloud_recent_days=0)
        assert result.downloaded_count == 1
        assert not asset.deleted


def test_edited_local_file_is_preserved_and_retention_deferred() -> None:
    """Local content identity cannot be inferred from length."""
    with _review_temp() as folder:
        destination = Path(folder)
        asset = DummyAsset("a", "a.jpg")
        _sync_case(destination, [asset])
        path = destination / "a.jpg"
        path.write_bytes(b"Z" * 10)
        result = _sync_case(destination, [asset], keep_icloud_recent_days=0)
        assert not result.short_circuited
        assert not asset.deleted
        assert path.read_bytes() == b"Z" * 10
        assert (destination / result.items[0].path).read_bytes() == b"a:original"


@pytest.mark.parametrize("kind", ["thumb", "medium", "alternative", "sidecar", "live"])
def test_incomplete_original_selection_blocks_retention(kind: str) -> None:
    """Preview-only and partial compound assets are not complete archives."""
    with _review_temp() as folder:
        asset = DummyAsset("a", "a.jpg", is_live_photo=kind == "live")
        if kind != "live":
            resource = PhotoResource(
                key=kind,
                filename=f"{kind}.jpg",
                url="https://example.invalid",
                size=len(f"a:{kind}"),
                type="public.jpeg",
            )
            if kind in {"thumb", "medium"}:
                asset.resources = {kind: resource}
            else:
                asset.resources[kind] = resource
        result = _sync_case(Path(folder), [asset], keep_icloud_recent_days=0)
        assert result.downloaded_count == 1
        assert not asset.deleted


def test_occupied_and_relocated_paths_are_preserved() -> None:
    """An unmanaged path remains untouched and the suffix is reused."""
    with _review_temp() as folder:
        destination = Path(folder) / "before"
        destination.mkdir()
        (destination / "a.jpg").write_bytes(b"local only")
        asset = DummyAsset("a", "a.jpg")
        result = _sync_case(destination, [asset])
        saved = result.items[0].path
        assert saved != "a.jpg"
        assert (destination / "a.jpg").read_bytes() == b"local only"
        assert _sync_case(destination, [asset], "2").downloaded_count == 0
        moved = destination.with_name("after")
        destination.rename(moved)
        (moved / saved).write_bytes(b"local edit")
        result = _sync_case(moved, [asset])
        assert (moved / saved).read_bytes() == b"local edit"
        assert (moved / result.items[0].path).read_bytes() == b"a:original"


def test_incomplete_inventory_preserves_tracked_files_and_recovers() -> None:
    """Missing resource metadata proves neither removal nor completion."""
    with _review_temp() as folder:
        destination = Path(folder)
        a, b = DummyAsset("a", "a.jpg"), DummyAsset("b", "b.jpg")
        _sync_case(destination, [a])
        a_resources, b_resources = a.resources, b.resources
        a.resources = {}
        b.resources = {}
        result = _sync_case(destination, [a, b], "2", auto_delete=True)
        assert result.deleted_count == 0
        assert (destination / "a.jpg").exists()
        a.resources, b.resources = a_resources, b_resources
        result = _sync_case(destination, [a, b], "2")
        assert not result.short_circuited
        assert (destination / "b.jpg").exists()


def test_early_stop_does_not_save_complete_cursor() -> None:
    """A subsequent full pass recovers skipped assets even at the same cursor."""
    with _review_temp() as folder:
        destination = Path(folder)
        a, b = DummyAsset("a", "a.jpg"), DummyAsset("b", "b.jpg")
        _sync_case(destination, [a])
        _sync_case(destination, [a, b], "2", until_found=1)
        result = _sync_case(destination, [a, b], "2")
        assert not result.short_circuited
        assert (destination / "b.jpg").exists()


@pytest.mark.parametrize("delete_result", [True, False])
def test_archive_protection_survives_policy_switch(delete_result: bool) -> None:
    """Persist protection before deletion, even when confirmation is lost."""
    with _review_temp() as folder:
        destination = Path(folder)
        a = DummyAsset("a", "a.jpg")
        with patch.object(a, "delete", return_value=delete_result) as delete:
            _sync_case(destination, [a], keep_icloud_recent_days=0)
            delete.assert_called_once()
        result = _sync_case(destination, [], "2", auto_delete=True)
        assert result.deleted_count == 0
        assert (destination / "a.jpg").exists()


def test_exif_failure_never_publishes_invalid_file() -> None:
    """A truncated staging file must not replace the previously saved original."""
    with _review_temp() as folder:
        destination = Path(folder)
        a = DummyAsset("a", "a.jpg", payloads={"original": MINIMAL_JPEG})
        _sync_case(destination, [a])

        def fail_after_truncation(path: Path, _data: bytes) -> int:
            with path.open("wb"):
                raise OSError("write failed")

        with patch.object(Path, "write_bytes", fail_after_truncation):
            result = _sync_case(
                destination, [a], "2", set_exif_datetime=True, keep_icloud_recent_days=0
            )
        assert not a.deleted
        assert result.downloaded_count == 0
        assert (destination / "a.jpg").read_bytes() == MINIMAL_JPEG
        assert not list(destination.glob(".pyicloud-sync-*"))
        with SQLitePhotoSyncState(Path(result.state_path)) as state:
            assert state.get_sync_cursor() is None


def test_account_mismatch_rejects_cleanup() -> None:
    """A second account cannot adopt the first account's manifest."""
    with _review_temp() as folder:
        destination = Path(folder)
        _sync_case(destination, [DummyAsset("a", "a.jpg")])
        second = DummyService(DummyAlbum("All Photos", []), cursor="2")
        second.params["dsid"] = "other-account"
        with pytest.raises(PhotosServiceException, match="another account"):
            run_photo_sync(
                second, PhotoSyncOptions(directory=destination, auto_delete=True)
            )
        assert (destination / "a.jpg").exists()


def test_preview_plans_destruction_without_mutation() -> None:
    """Both local and remote removal preview paths are side-effect free."""
    with _review_temp() as folder:
        destination = Path(folder)
        asset = DummyAsset("a", "a.jpg")
        original = _sync_case(destination, [asset])
        state_path = Path(original.state_path)
        before = {
            path: path.read_bytes() for path in destination.rglob("*") if path.is_file()
        }
        remote = _sync_case(
            destination, [asset], "2", dry_run=True, keep_icloud_recent_days=0
        )
        local = _sync_case(destination, [], "2", dry_run=True, auto_delete=True)
        assert any(
            item.action == "would-delete" and item.resource_key == "remote"
            for item in remote.items
        )
        assert any(
            item.action == "would-delete" and item.resource_key == "original"
            for item in local.items
        )
        assert not asset.deleted
        assert (destination / "a.jpg").exists()
        assert state_path in before
        assert {
            path: path.read_bytes() for path in destination.rglob("*") if path.is_file()
        } == before


def test_concurrent_publication_does_not_overwrite_existing_file() -> None:
    """An entry that appears after path selection survives atomic publication."""
    with _review_temp() as folder:
        destination = Path(folder)
        path = destination / "a.jpg"
        path.write_bytes(b"other writer")
        with pytest.raises(FileExistsError):
            sync_module._atomic_write_bytes(path, b"photo")
        assert path.read_bytes() == b"other writer"


def test_remote_removal_must_be_confirmed() -> None:
    """An omitted asset with no authoritative deletion evidence survives."""
    with _review_temp() as folder:
        destination = Path(folder)
        _sync_case(destination, [DummyAsset("a", "a.jpg")])
        with patch.object(DummyLibrary, "confirms_asset_removed", return_value=False):
            result = _sync_case(destination, [], "2", auto_delete=True)
        assert result.deleted_count == 0
        assert (destination / "a.jpg").exists()


def test_missing_capture_date_does_not_authorize_retention() -> None:
    """Use the real record parser, whose display date falls back to the epoch."""
    with _review_temp() as destination:
        master = cast(
            CKRecord,
            {
                "recordName": "master",
                "fields": {
                    "resOriginalRes": {
                        "value": {"downloadURL": "https://example.invalid", "size": 4}
                    },
                    "resOriginalFileType": {"value": "public.jpeg"},
                },
            },
        )
        asset = PhotoAsset(
            cast(PhotosService, None),
            master,
            cast(CKRecord, {"recordName": "a", "fields": {}}),
        )
        assert asset.asset_date.timestamp() == 0
        with (
            patch.object(asset, "download_stream", side_effect=_stream_data),
            patch.object(asset, "delete", return_value=True) as delete,
        ):
            result = _sync_case(destination, [asset], keep_icloud_recent_days=365)
            assert result.downloaded_count == 1
            delete.assert_not_called()


def test_legacy_manifest_recovery_does_not_adopt_unverified_bytes() -> None:
    """Migration invalidates a legacy cursor and preserves its archived files."""
    with _review_temp() as destination:
        options = PhotoSyncOptions(directory=destination)
        state_path = options.state_path()
        state_path.parent.mkdir()
        (destination / "a.jpg").write_bytes(b"old archive")
        conn = sqlite3.connect(state_path)
        try:
            conn.executescript(
                """
                CREATE TABLE sync_meta (key TEXT PRIMARY KEY, value TEXT);
                INSERT INTO sync_meta VALUES('sync_cursor', 'cursor');
                CREATE TABLE synced_resources (
                    asset_id TEXT, resource_key TEXT, relative_path TEXT,
                    size INTEGER, checksum TEXT, downloaded_at TEXT,
                    PRIMARY KEY(asset_id, resource_key)
                );
                INSERT INTO synced_resources
                    VALUES('a','original','a.jpg',11,NULL,NULL);
                """
            )
        finally:
            conn.close()
        result = _sync_case(destination, [], auto_delete=True)
        assert result.deleted_count == 0
        assert (destination / "a.jpg").read_bytes() == b"old archive"
        with SQLitePhotoSyncState(state_path) as state:
            row = state.get_resource("a", "original")
            assert row is not None
            assert row.archived
            assert row.local_digest is None


def test_destination_lock_rejects_overlapping_writer() -> None:
    """A second writer cannot race cleanup or archive protection."""
    assets = [DummyAsset("a", "a.jpg")]
    with (
        _review_temp() as destination,
        lock_photo_destination(destination),
        pytest.raises(PhotosServiceException, match="destination lock"),
    ):
        _sync_case(destination, assets)


def test_existing_xmp_sidecar_is_preserved() -> None:
    """A sidecar with user edits is not replaced on later syncs."""
    with _review_temp() as destination:
        asset = DummyAsset("a", "a.jpg")
        first = _sync_case(destination, [asset], xmp_sidecar=True)
        assert first.downloaded_count == 1
        sidecar = destination / "a.jpg.xmp"
        sidecar.write_bytes(b"user metadata")
        _sync_case(destination, [asset], "2", xmp_sidecar=True)
        assert sidecar.read_bytes() == b"user metadata"


def test_cleanup_preserves_changed_tracked_file() -> None:
    """Even a confirmed removal cannot delete a user-modified file."""
    with _review_temp() as destination:
        asset = DummyAsset("a", "a.jpg")
        _sync_case(destination, [asset])
        path = destination / "a.jpg"
        path.write_bytes(b"0123456789")
        assert _sync_case(destination, [], "2", auto_delete=True).deleted_count == 0
        assert path.read_bytes() == b"0123456789"


def test_reused_original_without_fingerprint_is_rechecked() -> None:
    """When the revision fingerprint is unknown, compare the remote bytes again."""
    with _review_temp() as destination:
        asset = DummyAsset("a", "a.jpg")
        asset.resources["original"].checksum = None
        _sync_case(destination, [asset])
        with patch.object(asset, "download", return_value=b"0123456789"):
            result = _sync_case(destination, [asset], "2", keep_icloud_recent_days=0)
            assert result.downloaded_count == 1
            assert not asset.deleted
            assert (destination / result.items[0].path).read_bytes() == b"0123456789"
            assert (destination / "a.jpg").read_bytes() == b"a:original"
            _sync_case(destination, [asset], "3", keep_icloud_recent_days=0)
        assert asset.deleted


def test_retention_requires_durable_directory_entries() -> None:
    """When the directory cannot be flushed, do not request remote deletion."""
    with _review_temp() as destination:
        asset = DummyAsset("a", "a.jpg")
        _sync_case(destination, [asset])
        with patch("pyicloud.services.photos.sync.os.fsync", side_effect=OSError):
            result = _sync_case(destination, [asset], keep_icloud_recent_days=0)
        assert not asset.deleted
        assert result.deleted_count == 0
        assert (destination / "a.jpg").read_bytes() == b"a:original"


def test_missing_account_blocks_destructive_sync() -> None:
    """Unknown ownership is insufficient for either deletion policy."""
    with _review_temp() as destination:
        service = DummyService(DummyAlbum("All Photos", []), cursor="1")
        service.params.clear()
        with pytest.raises(PhotosServiceException, match="identified account"):
            run_photo_sync(
                service, PhotoSyncOptions(directory=destination, auto_delete=True)
            )


def test_sidecar_creation_race_preserves_other_writer() -> None:
    """A concurrent sidecar creation must not clobber another writer."""
    with _review_temp() as destination:
        asset = DummyAsset("a", "a.jpg")
        _sync_case(destination, [asset])
        sidecar = destination / "a.jpg.xmp"

        def create_racing_sidecar(_source: Any, path: Path) -> None:
            assert path == sidecar.resolve()
            path.write_bytes(b"user metadata")
            raise FileExistsError

        with patch(
            "pyicloud.services.photos.materialize.os.link",
            side_effect=create_racing_sidecar,
        ):
            _sync_case(destination, [asset], "2", xmp_sidecar=True)
        assert sidecar.read_bytes() == b"user metadata"
        assert not list(destination.glob(".pyicloud-xmp-*"))


def test_xmp_sidecar_respects_umask_permissions() -> None:
    """New sidecars do not inherit mkstemp's restrictive 0600 mode."""

    previous_umask = os.umask(0o022)
    try:
        with _review_temp() as destination:
            asset = DummyAsset("a", "a.jpg")
            _sync_case(destination, [asset], xmp_sidecar=True)
            sidecar = destination / "a.jpg.xmp"
            assert stat.S_IMODE(sidecar.stat().st_mode) == 0o644
    finally:
        os.umask(previous_umask)


def _reject_hard_link(_source: Any, _target: Any) -> None:
    raise OSError(errno.EOPNOTSUPP, "Operation not supported")


def test_xmp_sidecar_fallback_without_hard_links() -> None:
    """Unsupported hard-link filesystems still publish exclusive sidecars."""

    with _review_temp() as destination:
        asset = DummyAsset("a", "a.jpg")
        _sync_case(destination, [asset])
        sidecar = destination / "a.jpg.xmp"

        with patch(
            "pyicloud.services.photos.materialize.os.link",
            side_effect=_reject_hard_link,
        ):
            _sync_case(destination, [asset], "2", xmp_sidecar=True)

        assert "pyicloud photos-cloudkit" in sidecar.read_text()
        assert not list(destination.glob(".pyicloud-xmp-*"))


def test_xmp_sidecar_fallback_race_preserves_other_writer() -> None:
    """An occupied path created during fallback is never replaced."""

    with _review_temp() as destination:
        asset = DummyAsset("a", "a.jpg")
        _sync_case(destination, [asset])
        sidecar = destination / "a.jpg.xmp"
        real_open = os.open

        def racing_open(path: Any, flags: int, mode: int = 0o777) -> int:
            if Path(path).resolve() == sidecar.resolve():
                sidecar.write_bytes(b"user metadata")
                raise FileExistsError
            return real_open(path, flags, mode)

        with (
            patch(
                "pyicloud.services.photos.materialize.os.link",
                side_effect=_reject_hard_link,
            ),
            patch(
                "pyicloud.services.photos.materialize.os.open",
                side_effect=racing_open,
            ),
        ):
            _sync_case(destination, [asset], "2", xmp_sidecar=True)

        assert sidecar.read_bytes() == b"user metadata"
        assert not list(destination.glob(".pyicloud-xmp-*"))


def test_xmp_sidecar_unrelated_link_error_propagates() -> None:
    """Only hard-link-unsupported errors trigger the exclusive-write fallback."""

    with _review_temp() as destination:
        asset = DummyAsset("a", "a.jpg")
        _sync_case(destination, [asset])

        def fail_link(_source: Any, _target: Any) -> None:
            raise OSError(errno.ENOSPC, "No space left on device")

        with patch(
            "pyicloud.services.photos.materialize.os.link", side_effect=fail_link
        ):
            with pytest.raises(OSError, match="No space left"):
                materialize_module.write_xmp_sidecar(
                    path=destination / "a.jpg",
                    asset_record=asset._asset_record,
                    dry_run=False,
                )
            result = _sync_case(
                destination, [asset], "2", xmp_sidecar=True, keep_icloud_recent_days=0
            )
        assert any(item.reason == "local-metadata-failed" for item in result.items)
        assert not asset.deleted
        assert (destination / "a.jpg").read_bytes() == b"a:original"
        assert not (destination / "a.jpg.xmp").exists()
        assert not list(destination.glob(".pyicloud-xmp-*"))


def test_xmp_sidecar_fallback_cleans_up_on_write_failure() -> None:
    """A failed fallback write removes the partial sidecar."""

    with _review_temp() as destination:
        sidecar = destination / "a.jpg.xmp"
        with (
            patch(
                "pyicloud.services.photos.materialize.os.fsync",
                side_effect=OSError("disk full"),
            ),
            pytest.raises(OSError, match="disk full"),
        ):
            materialize_module._write_exclusive_path(sidecar, b"data")
        assert not sidecar.exists()


def test_xmp_sidecar_fallback_cleanup_keeps_replacement() -> None:
    """Cleanup must not unlink a sidecar replaced by another writer."""

    with _review_temp() as destination:
        sidecar = destination / "a.jpg.xmp"

        def replace_then_fail(_fd: int) -> None:
            sidecar.unlink()
            sidecar.write_bytes(b"user metadata")
            raise OSError("disk full")

        with (
            patch(
                "pyicloud.services.photos.materialize.os.fsync",
                side_effect=replace_then_fail,
            ),
            pytest.raises(OSError, match="disk full"),
        ):
            materialize_module._write_exclusive_path(sidecar, b"data")
        assert sidecar.read_bytes() == b"user metadata"


def test_xmp_sidecar_publish_survives_removed_staging_file() -> None:
    """A staging file removed externally must not fail a published sidecar."""

    with _review_temp() as destination:
        asset = DummyAsset("a", "a.jpg")
        real_unlink = os.unlink

        def unlink_if_not_staging(path: Any) -> None:
            if Path(path).name.startswith(".pyicloud-xmp-"):
                real_unlink(path)
                raise FileNotFoundError(path)
            real_unlink(path)

        with patch(
            "pyicloud.services.photos.materialize.os.unlink",
            side_effect=unlink_if_not_staging,
        ):
            _sync_case(destination, [asset], xmp_sidecar=True)

        assert "pyicloud photos-cloudkit" in (destination / "a.jpg.xmp").read_text()
        assert not list(destination.glob(".pyicloud-xmp-*"))


def test_archive_protection_across_manifests() -> None:
    """A second manifest cannot take over a path claimed by another target."""
    with _review_temp() as destination:
        asset = DummyAsset("a", "a.jpg")
        first = destination / "state-a"
        second = destination / "state-b"
        _sync_case(destination, [asset], state_dir=first)
        (destination / "a.jpg").unlink()
        archive = _sync_case(
            destination, [asset], state_dir=second, keep_icloud_recent_days=0
        )
        assert asset.deleted
        archived = destination / archive.items[0].path
        assert archived.name != "a.jpg"
        assert archived.read_bytes() == b"a:original"
        _sync_case(destination, [], "2", state_dir=first, auto_delete=True)
        assert archived.read_bytes() == b"a:original"


@pytest.mark.parametrize(
    "names", [("IMG.JPG", "img.jpg"), ("café.jpg", "cafe\u0301.jpg")]
)
def test_path_aliases_cannot_claim_archives(names: tuple[str, str]) -> None:
    """Case and Unicode aliases must never reuse another resource's claim."""
    with _review_temp() as destination:
        first = DummyAsset("a", names[0], payloads={"original": b"same"})
        second = DummyAsset("b", names[1], payloads={"original": b"same"})
        preview = _sync_case(destination, [first, second], dry_run=True)
        assert preview.items[0].path == names[0]
        assert preview.items[1].path != names[1]
        _sync_case(destination, [first])
        (destination / names[0]).unlink()
        result = _sync_case(destination, [second], "2", keep_icloud_recent_days=0)
        archived = destination / result.items[0].path
        assert second.deleted
        assert result.items[0].path != names[1]
        _sync_case(destination, [], "3", auto_delete=True)
        assert archived.read_bytes() == b"same"


@pytest.mark.parametrize(
    "field", ["resOriginalAltFingerprint", "resSidecarFingerprint"]
)
def test_compound_fingerprint_blocks_remote_retention(field: str) -> None:
    """An unavailable component can still be established by the fingerprint."""
    with _review_temp() as destination:
        master = CKRecord.model_validate({
            "recordName": "master",
            "recordType": "CPLMaster",
            "fields": {
                "resOriginalRes": {
                    "type": "ASSETID",
                    "value": {"downloadURL": "https://example.invalid", "size": 4},
                },
                "itemType": {"type": "STRING", "value": "public.jpeg"},
                field: {"type": "STRING", "value": "fingerprint"},
            },
        })
        raw = CKRecord.model_validate({
            "recordName": "a",
            "recordType": "CPLAsset",
            "fields": {"assetDate": {"type": "TIMESTAMP", "value": 1000}},
        })
        asset = PhotoAsset(cast(PhotosService, None), master, raw)
        assert asset.has_unarchived_components
        with (
            patch.object(asset, "download_stream", side_effect=_stream_data),
            patch.object(asset, "delete") as delete,
        ):
            _sync_case(destination, [asset], keep_icloud_recent_days=0)
            delete.assert_not_called()


def test_live_companion_without_file_type_is_archived() -> None:
    """A companion token, not just its type, identifies a Live Photo."""
    with _review_temp() as destination:
        master = CKRecord.model_validate({
            "recordName": "master",
            "recordType": "CPLMaster",
            "fields": {
                "itemType": {"type": "STRING", "value": "public.jpeg"},
                "resOriginalRes": {
                    "type": "ASSETID",
                    "value": {
                        "downloadURL": "https://example.invalid/photo",
                        "size": 4,
                    },
                },
                "resOriginalVidComplRes": {
                    "type": "ASSETID",
                    "value": {
                        "downloadURL": "https://example.invalid/video",
                        "size": 5,
                    },
                },
            },
        })
        raw = CKRecord.model_validate({
            "recordName": "a",
            "recordType": "CPLAsset",
            "fields": {"assetDate": {"type": "TIMESTAMP", "value": 1000}},
        })
        asset = PhotoAsset(cast(PhotosService, None), master, raw)
        assert asset.is_live_photo
        assert asset.resources["original_video"].filename.endswith(".MOV")
        with (
            patch.object(
                asset,
                "download_stream",
                side_effect=[_stream_data(), _stream_data(b"video")],
            ),
            patch.object(asset, "delete", return_value=True) as delete,
        ):
            result = _sync_case(destination, [asset], keep_icloud_recent_days=0)
        assert result.downloaded_count == 2
        delete.assert_called_once()


def test_cleanup_replacement_after_verification_preserved() -> None:
    """A different file arriving between verification and rename is never deleted."""
    with _review_temp() as destination:
        asset = DummyAsset("a", "a.jpg")
        _sync_case(destination, [asset])
        path = destination / "a.jpg"
        replace_file = os.replace

        def race(source: Path, target: Path) -> None:
            if source == path.resolve():
                source.unlink()
                source.write_bytes(b"replacement")
            replace_file(source, target)

        with patch("pyicloud.services.photos.sync.os.replace", side_effect=race):
            result = _sync_case(destination, [], "2", auto_delete=True)
        assert result.deleted_count == 0
        assert path.read_bytes() == b"replacement"


def test_cleanup_quarantine_preserves_both_concurrent_files() -> None:
    """Restoration cannot overwrite a second concurrent arrival."""
    with _review_temp() as destination:
        _sync_case(destination, [DummyAsset("a", "a.jpg")])
        path = destination / "a.jpg"
        replace_file = os.replace

        def race(source: Path, target: Path) -> None:
            source.unlink()
            source.write_bytes(b"first replacement")
            replace_file(source, target)
            source.write_bytes(b"second replacement")

        with patch("pyicloud.services.photos.sync.os.replace", side_effect=race):
            result = _sync_case(destination, [], "2", auto_delete=True)
        assert result.deleted_count == 0
        assert path.read_bytes() == b"second replacement"
        assert [p.read_bytes() for p in destination.glob(".pyicloud-quarantine-*")] == [
            b"first replacement"
        ]


def test_identical_replacement_is_not_owned() -> None:
    """Equal content alone cannot authorize deleting another writer's file."""
    with _review_temp() as destination:
        _sync_case(destination, [DummyAsset("a", "a.jpg")])
        path = destination / "a.jpg"
        path.rename(destination / "saved.jpg")
        path.write_bytes(b"a:original")
        assert _sync_case(destination, [], "2", auto_delete=True).deleted_count == 0
        assert path.read_bytes() == b"a:original"


def test_retention_revalidates_after_protection_is_persisted() -> None:
    """An edit during the archive-state commit must prevent the remote request."""
    with _review_temp() as destination:
        asset = DummyAsset("a", "a.jpg")
        _sync_case(destination, [asset])
        upsert = SQLitePhotoSyncState.upsert_resource

        def edit_after_protection(
            state: SQLitePhotoSyncState, resource: SyncedPhotoResource
        ) -> None:
            upsert(state, resource)
            if resource.archived and resource.resource_key == "original":
                (destination / "a.jpg").write_bytes(b"replacement")

        with patch.object(
            SQLitePhotoSyncState, "upsert_resource", edit_after_protection
        ):
            result = _sync_case(destination, [asset], "2", keep_icloud_recent_days=0)
        assert not asset.deleted
        assert result.deleted_count == 0


def test_unknown_fingerprint_changed_bytes_are_downloaded_without_retention() -> None:
    """A changed cursor with a same-size revision must materialize the new bytes."""
    with _review_temp() as destination:
        asset = DummyAsset("a", "a.jpg")
        asset.resources["original"].checksum = None
        _sync_case(destination, [asset])
        with patch.object(asset, "download", return_value=b"0123456789"):
            result = _sync_case(destination, [asset], "2")
            assert result.downloaded_count == 1
            assert (destination / result.items[0].path).read_bytes() == b"0123456789"
            assert _sync_case(destination, [asset], "3").downloaded_count == 0


def test_exif_policy_disabled_bypasses_same_cursor() -> None:
    """Switching to untouched originals must not short-circuit an edited file."""
    with _review_temp() as destination:
        asset = DummyAsset("a", "a.jpg", payloads={"original": MINIMAL_JPEG})
        _sync_case(destination, [asset], set_exif_datetime=True)
        result = _sync_case(destination, [asset])
        assert not result.short_circuited
        assert result.downloaded_count == 1
        assert (destination / result.items[0].path).read_bytes() == MINIMAL_JPEG


def test_recent_undated_asset_is_retried_at_same_cursor() -> None:
    """Missing date metadata cannot mark a filtered pass complete."""
    with _review_temp() as destination:
        a, b = DummyAsset("a", "a.jpg"), DummyAsset("b", "b.jpg")
        b.asset_date = b.added_date = None
        result = _sync_case(destination, [a, b], recent=1)
        assert any(item.reason == "unknown-added-date" for item in result.items)
        b.asset_date = b.added_date = datetime.now(timezone.utc)
        result = _sync_case(destination, [a, b], recent=1)
        assert not result.short_circuited
        assert (destination / "b.jpg").exists()


def test_sidecar_failure_does_not_repeat_media_download() -> None:
    """The media claim must be committed independently of optional metadata."""
    with _review_temp() as destination:
        asset = DummyAsset("a", "a.jpg")
        with patch(
            "pyicloud.services.photos.sync.write_xmp_sidecar", side_effect=OSError
        ):
            result = _sync_case(
                destination, [asset], xmp_sidecar=True, keep_icloud_recent_days=0
            )
            assert result.downloaded_count == 1
            assert not asset.deleted
            assert any(item.reason == "local-metadata-failed" for item in result.items)
            assert (
                _sync_case(destination, [asset], xmp_sidecar=True).downloaded_count == 0
            )
        result = _sync_case(destination, [asset], xmp_sidecar=True)
        assert result.downloaded_count == 0
        assert (destination / "a.jpg.xmp").exists()
        assert asset.downloaded_versions == ["original"]


def test_unsupported_hard_link_reports_destination_requirement() -> None:
    """A filesystem without safe publication support must fail explicitly."""
    assets = [DummyAsset("a", "a.jpg")]
    with _review_temp() as destination:
        with (
            patch(
                "pyicloud.services.photos.sync.os.link",
                side_effect=OSError(errno.ENOTSUP, "not supported"),
            ),
            pytest.raises(PhotosServiceException, match="hard-link support"),
        ):
            _sync_case(destination, assets)
        assert not list(destination.glob(".pyicloud-sync-*"))
        assert not (destination / "a.jpg").exists()


def test_missing_resource_metadata_reported() -> None:
    """An asset with no download metadata must be visible in the result."""
    with _review_temp() as destination:
        asset = DummyAsset("a", "a.jpg", resources={})
        result = _sync_case(destination, [asset])
        assert result.skipped_count == 1
        assert result.items[0].reason == "missing-resource-metadata"


def test_unknown_revision_failed_download_keeps_pass_incomplete() -> None:
    """An unconfirmed remote revision cannot be recorded as verified."""
    with _review_temp() as destination:
        asset = DummyAsset("a", "a.jpg")
        asset.resources["original"].checksum = None
        _sync_case(destination, [asset])
        with patch.object(asset, "download", return_value=b""):
            result = _sync_case(destination, [asset], "2")
        assert any(item.reason == "unverified-remote-revision" for item in result.items)
        with SQLitePhotoSyncState(Path(result.state_path)) as state:
            assert state.get_sync_cursor() is None
        assert (destination / "a.jpg").read_bytes() == b"a:original"


def test_retention_legacy_claim_is_not_adopted() -> None:
    """Migration must not grant deletion authority to a pre-registry manifest."""
    with _review_temp() as destination:
        asset = DummyAsset("a", "a.jpg")
        _sync_case(destination, [asset])
        registry = destination / ".pyicloud-state" / "paths.sqlite3"
        registry.unlink()
        result = _sync_case(destination, [asset], "2", keep_icloud_recent_days=0)
        assert not asset.deleted
        assert result.downloaded_count == 1
        assert result.items[0].path != "a.jpg"
        assert (destination / "a.jpg").read_bytes() == b"a:original"
        _sync_case(destination, [asset], "3", keep_icloud_recent_days=0)
        assert asset.deleted


def test_exif_without_fingerprint_does_not_repeat_download_publication() -> None:
    """Track the original digest separately from the transformed JPEG digest."""
    with _review_temp() as destination:
        asset = DummyAsset("a", "a.jpg", payloads={"original": MINIMAL_JPEG})
        asset.resources["original"].checksum = None
        _sync_case(destination, [asset], set_exif_datetime=True)
        result = _sync_case(destination, [asset], "2", set_exif_datetime=True)
        assert result.downloaded_count == 0
        assert len(list(destination.glob("*.jpg"))) == 1


def test_durable_archive_flushes_new_destination_ancestors() -> None:
    """Nested directory creation must be durable before requesting deletion."""
    with _review_temp() as folder:
        destination = folder / "first" / "second" / "third"
        asset = DummyAsset("a", "a.jpg")
        paths: set[Path] = set()
        open_file = os.open

        def observe(path: Path, flags: int, *args: Any, **kwargs: Any) -> int:
            if isinstance(path, Path):
                paths.add(path)
            return open_file(path, flags, *args, **kwargs)

        with patch("pyicloud.services.photos.sync.os.open", side_effect=observe):
            _sync_case(destination, [asset], keep_icloud_recent_days=0)
        assert asset.deleted
        assert {
            folder.resolve(),
            destination.parent.parent.resolve(),
            destination.parent.resolve(),
            destination.resolve(),
        } <= paths


def test_redirected_registry_is_rejected() -> None:
    """Do not write a destination's shared registry into another directory."""
    assets = [DummyAsset("a", "a.jpg")]
    with _review_temp() as folder:
        destination = folder / "destination"
        destination.mkdir()
        (destination / ".pyicloud-state").symlink_to(folder)
        try:
            with pytest.raises(PhotosServiceException, match="redirected destination"):
                _sync_case(destination, assets)
        finally:
            (destination / ".pyicloud-state").unlink()


def test_publication_replacement_cannot_authorize_remote_deletion() -> None:
    """The recorded identity must come from the staged file, not its final path."""
    with _review_temp() as destination:
        asset = DummyAsset("a", "a.jpg")
        link = os.link

        def race(source: str, target: Path) -> None:
            link(source, target)
            target.unlink()
            target.write_bytes(b"a:original")

        with patch("pyicloud.services.photos.sync.os.link", side_effect=race):
            result = _sync_case(destination, [asset], keep_icloud_recent_days=0)
        assert not asset.deleted
        assert result.deleted_count == 0
        assert (destination / "a.jpg").read_bytes() == b"a:original"


def test_staged_digest_uses_bounded_reads() -> None:
    """Ordinary media staging must not read the entire staged file into memory."""
    with _review_temp() as destination:
        data = b"data" * (1024 * 1024)
        with patch.object(Path, "read_bytes", side_effect=AssertionError):
            result = _sync_case(
                destination, [DummyAsset("a", "a.jpg", payloads={"original": data})]
            )
        assert result.downloaded_count == 1
        assert (destination / "a.jpg").read_bytes() == data


def test_ambiguous_primary_media_type_with_companion_is_not_deleted() -> None:
    """A primary movie classification cannot hide an original video companion."""
    with _review_temp() as destination:
        master = CKRecord.model_validate({
            "recordName": "master",
            "recordType": "CPLMaster",
            "fields": {
                "resOriginalRes": {
                    "type": "ASSETID",
                    "value": {"downloadURL": "https://example.invalid", "size": 4},
                },
                "resOriginalVidComplFingerprint": {
                    "type": "STRING",
                    "value": "companion",
                },
            },
        })
        raw = CKRecord.model_validate({
            "recordName": "a",
            "recordType": "CPLAsset",
            "fields": {"assetDate": {"type": "TIMESTAMP", "value": 1000}},
        })
        asset = PhotoAsset(cast(PhotosService, None), master, raw)
        assert asset.has_live_photo_components
        with (
            patch.object(asset, "download_stream", side_effect=_stream_data),
            patch.object(asset, "delete") as delete,
        ):
            _sync_case(destination, [asset], keep_icloud_recent_days=0)
            delete.assert_not_called()


@pytest.mark.parametrize(
    "kind", ["empty", "directory", "link", "edited", "missing", "invalid"]
)
def test_retention_requires_verified_xmp(kind: str) -> None:
    """Keep the original if the requested metadata cannot be verified."""
    with _review_temp() as folder:
        asset = DummyAsset("a", "a.jpg")
        sidecar = folder / "a.jpg.xmp"
        _sync_case(folder, [asset], xmp_sidecar=True)
        data = sidecar.read_bytes()
        sidecar.unlink()
        if kind == "directory":
            sidecar.mkdir()
        elif kind == "link":
            sidecar.symlink_to(folder / "absent")
        elif kind == "edited":
            sidecar.write_bytes(data.replace(b"pyicloud", b"modified"))
        elif kind == "empty":
            sidecar.touch()
        elif kind == "invalid":
            sidecar.write_bytes(b"<broken")
        else:
            del asset._asset_record
        result = _sync_case(
            folder, [asset], "2", xmp_sidecar=True, keep_icloud_recent_days=0
        )
        assert not asset.deleted
        assert any(item.reason == "unverified-xmp" for item in result.items)
        assert asset.downloaded_versions == ["original"]


def test_retention_accepts_regenerated_xmp() -> None:
    """A missing export can be repaired without downloading media again."""
    with _review_temp() as folder:
        asset = DummyAsset("a", "a.jpg")
        _sync_case(folder, [asset], xmp_sidecar=True)
        (folder / "a.jpg.xmp").unlink()
        _sync_case(folder, [asset], "2", xmp_sidecar=True, keep_icloud_recent_days=0)
        assert asset.deleted
        assert asset.downloaded_versions == ["original"]


def test_invalid_generated_xmp_blocks_retention() -> None:
    """A byte match alone cannot validate a caption containing a control character."""
    with _review_temp() as folder:
        asset = DummyAsset(
            "a", "a.jpg", asset_record={"fields": {"captionEnc": {"value": "YQFi"}}}
        )
        result = _sync_case(
            folder, [asset], xmp_sidecar=True, keep_icloud_recent_days=0
        )
        assert b"a\x01b" in (folder / "a.jpg.xmp").read_bytes()
        assert not asset.deleted
        assert any(item.reason == "unverified-xmp" for item in result.items)


@pytest.mark.parametrize("repeat", [False, True])
def test_partial_album_retries_same_cursor(mock_photo_album: Any, repeat: bool) -> None:
    """An empty or repeated page must not seal a partial inventory."""
    assets = [DummyAsset(str(i), f"{i}.jpg") for i in range(5)]
    mock_photo_album._page_size = 4
    service = DummyService(mock_photo_album, cursor="same")
    with (
        _review_temp() as folder,
        patch.object(mock_photo_album, "_get_len", return_value=5),
    ):
        options = PhotoSyncOptions(directory=folder)
        with patch.object(
            mock_photo_album,
            "_get_photos_at",
            side_effect=[assets[:2], assets[:2] if repeat else []],
        ) as pages:
            first = run_photo_sync(service, options)
            assert pages.call_count == 2
            assert first.downloaded_count == 2
            assert any(item.reason == "incomplete-album-scan" for item in first.items)
        with patch.object(
            mock_photo_album, "_get_photos_at", side_effect=[assets[:4], assets[4:]]
        ):
            second = run_photo_sync(service, options)
            assert not second.short_circuited
            assert second.downloaded_count == 3
            assert run_photo_sync(service, options).short_circuited
        assert all(asset.downloaded_versions == ["original"] for asset in assets)


@pytest.mark.parametrize("expected", [0, 3])
def test_partial_album_blocks_deletion(mock_photo_album: Any, expected: int) -> None:
    """A count disagreement in either direction prevents both forms of deletion."""
    asset = DummyAsset("a", "a.jpg")
    service = DummyService(mock_photo_album, cursor="next")
    with (
        _review_temp() as folder,
        patch.object(mock_photo_album, "_get_len", return_value=expected),
        patch.object(mock_photo_album, "_get_photos_at", return_value=[asset]),
        patch.object(
            service.libraries["root"], "confirms_asset_removed", return_value=True
        ) as confirm,
    ):
        _sync_case(folder, [DummyAsset("old", "old.jpg")])
        run_photo_sync(service, PhotoSyncOptions(directory=folder, auto_delete=True))
        confirm.assert_not_called()
        assert (folder / "old.jpg").exists()
        result = run_photo_sync(
            service, PhotoSyncOptions(directory=folder, keep_icloud_recent_days=0)
        )
        assert not asset.deleted
        assert any(item.reason == "incomplete-album-scan" for item in result.items)


def test_legacy_cursor_rechecks_inventory_once() -> None:
    """An old completion marker cannot conceal a missing photo after upgrade."""
    with _review_temp() as folder:
        first = DummyAsset("a", "a.jpg")
        result = _sync_case(folder, [first])
        with SQLitePhotoSyncState(Path(result.state_path)) as state:
            state.conn.execute(
                "UPDATE sync_meta SET key = 'sync_cursor' "
                "WHERE key = 'verified_sync_cursor'"
            )
            state.conn.commit()
        assets = [first, DummyAsset("b", "b.jpg")]
        assert _sync_case(folder, assets).downloaded_count == 1
        assert first.downloaded_versions == ["original"]
        assert _sync_case(folder, assets).short_circuited


def test_overlapping_albums_checked_individually(mock_photo_album: Any) -> None:
    """Membership in a second album counts even if the file was already seen."""
    asset = DummyAsset("a", "a.jpg")
    service = DummyService(DummyAlbum("First", [asset]), cursor="same")
    service.libraries["root"].albums.append(mock_photo_album)
    with (
        _review_temp() as folder,
        patch.object(mock_photo_album, "_get_len", side_effect=[2, 1]),
        patch.object(mock_photo_album, "_get_photos_at", return_value=[asset]),
    ):
        options = PhotoSyncOptions(directory=folder, albums=("First", "Test Album"))
        first = run_photo_sync(service, options)
        assert first.downloaded_count == 1
        assert any(item.reason == "incomplete-album-scan" for item in first.items)
        assert not run_photo_sync(service, options).short_circuited
        assert run_photo_sync(service, options).short_circuited
        assert asset.downloaded_versions == ["original"]


def _live_sync_asset() -> DummyAsset:
    asset = DummyAsset("live", "live.jpg", is_live_photo=True)
    asset.resources["original_video"] = PhotoResource(
        key="original_video",
        filename="live.mov",
        url="https://example.invalid/live.mov",
        size=len(b"live:original_video"),
        type="com.apple.quicktime-movie",
        checksum="video",
    )
    return asset


@pytest.mark.parametrize("missing", ["live.mov", "live.jpg"])
def test_until_found_repairs_live_pair_before_stopping(missing: str) -> None:
    """Neither half of a repaired pair can trigger an early stop."""
    with _review_temp() as folder:
        live = _live_sync_asset()
        _sync_case(folder, [live])
        (folder / missing).unlink()
        later = DummyAsset("later", "later.jpg")
        result = _sync_case(folder, [live, later], until_found=1)
        assert result.downloaded_count == 2
        assert (folder / missing).is_file()
        assert later.downloaded_versions == ["original"]


def test_until_found_counts_live_pair_once() -> None:
    """Two files from one asset cannot satisfy a two-asset threshold."""
    with _review_temp() as folder:
        live = _live_sync_asset()
        second = DummyAsset("second", "second.jpg")
        later = DummyAsset("later", "later.jpg")
        _sync_case(folder, [live, second])
        result = _sync_case(folder, [live, second, later], until_found=2)
        assert result.skipped_count == 3
        assert not later.downloaded_versions


def test_until_found_resets_on_incomplete_live_selection() -> None:
    """Missing companion metadata interrupts a streak even with a current still."""
    with _review_temp() as folder:
        first = DummyAsset("first", "first.jpg")
        live = _live_sync_asset()
        second = DummyAsset("second", "second.jpg")
        later = DummyAsset("later", "later.jpg")
        _sync_case(folder, [first, live, second])
        del live.resources["original_video"]
        _sync_case(folder, [first, live, second, later], until_found=2)
        assert later.downloaded_versions == ["original"]


def test_until_found_respects_skipped_video() -> None:
    """An intentionally excluded companion is not required for early stopping."""
    with _review_temp() as folder:
        live = _live_sync_asset()
        later = DummyAsset("later", "later.jpg")
        _sync_case(folder, [live], skip_videos=True)
        _sync_case(folder, [live, later], skip_videos=True, until_found=1)
        assert live.downloaded_versions == ["original"]
        assert not later.downloaded_versions


def test_stream_failure_cannot_publish_or_delete() -> None:
    """An interrupted stream leaves neither an archive claim nor a final file."""

    class StreamingAsset(DummyAsset):
        """Asset with interrupted transfer."""

        def download_stream(
            self, version: str, *, resume_dir: Path
        ) -> Generator[bytes]:
            """Yield only the prefix."""
            assert version == "original"
            assert resume_dir.name == "partials"
            yield b"abc"
            raise PhotosServiceException("interrupted")

    with _review_temp() as folder:
        asset = StreamingAsset("a", "a.jpg")
        with pytest.raises(PhotosServiceException, match="interrupted"):
            _sync_case(folder, [asset], resume=True, keep_icloud_recent_days=0)
        assert not asset.deleted
        assert not (folder / "a.jpg").exists()
        assert not list(folder.glob(".pyicloud-sync-*"))
        result = _sync_case(folder, [DummyAsset("a", "a.jpg")])
        assert result.downloaded_count == 1


def test_selection_routes_and_filters_whole_assets() -> None:
    """Filter original names before routing both halves of a Live Photo."""
    with _review_temp() as folder:
        live = _live_sync_asset()
        movie = DummyAsset("movie", "Film.MOV", item_type="movie")
        screen = DummyAsset("screen", "Café.png")
        assets = [live, movie, screen]
        with patch.object(screen, "is_screenshot", True, create=True):
            result = _sync_case(
                folder,
                assets,
                video_directory="Films",
                screenshot_directory="Screens",
                live_photo_directory="Live/Video",
                folder_structure="all",
            )
            assert {item.path for item in result.items} == {
                "Films/all/Film.MOV",
                "Screens/all/Café.png",
                "all/live.jpg",
                "Live/Video/all/live.mov",
            }
            preview = _sync_case(
                folder,
                assets,
                include_filename=("*.JPG", "*.png"),
                exclude_filename=("LIVE.*",),
                dry_run=True,
            )
            assert [item.asset_id for item in preview.items] == ["screen"]
            assert not _sync_case(
                folder,
                assets,
                skip_screenshots=True,
                include_filename=("*.png",),
                dry_run=True,
            ).items
            assert [
                item.asset_id
                for item in _sync_case(
                    folder, assets, videos_only=True, dry_run=True
                ).items
            ] == ["movie"]
            assert (
                _sync_case(
                    folder, assets, include_filename=("cafe\u0301.*",), dry_run=True
                ).listed_count
                == 1
            )


def test_photo_capture_window_selection() -> None:
    """Use inclusive lower and exclusive upper bounds with no added-date fallback."""
    with _review_temp() as folder:
        start = datetime(2026, 1, 1, tzinfo=timezone.utc)
        end = start + timedelta(days=1)
        missing = DummyAsset("missing", "missing.jpg")
        missing.asset_date = None
        assets = [
            DummyAsset("first", "first.jpg", asset_date=start),
            DummyAsset("last", "last.jpg", asset_date=end),
            missing,
        ]
        result = _sync_case(folder, assets, since=start, until=end, dry_run=True)
        assert [item.asset_id for item in result.items] == ["first", "missing"]
        assert result.items[-1].reason == "unknown-capture-date"
        with pytest.raises(PhotosServiceException):
            _sync_case(folder, assets, since=end, until=start)


@pytest.mark.parametrize(
    "settings",
    [
        {"video_directory": "../other"},
        {"video_directory": "folder/.pyicloud-state/other"},
        {"screenshot_directory": "/absolute"},
        {"live_photo_directory": ".PYICLOUD-STATE/other"},
        {"videos_only": True, "skip_videos": True},
        {"xmp_only": True, "resume": True},
        {"xmp_only": True, "auto_delete": True},
        {"exclude_filename": ("*.jpg",), "keep_icloud_recent_days": 1},
    ],
)
def test_invalid_photo_selection(settings: dict[str, Any]) -> None:
    """Reject unsafe routes and destructive or conflicting options before IO."""
    with pytest.raises(PhotosServiceException):
        _sync_case(TEST_BASE, [], **settings)


def test_xmp_export_only_without_resources() -> None:
    """Export one sidecar even without a media URL and preserve subsequent edits."""
    with _review_temp() as folder:
        asset = DummyAsset("photo", "photo.jpg", resources={})
        target = folder / "photo.jpg.xmp"
        assert (
            _sync_case(folder, [asset], xmp_only=True, dry_run=True).listed_count == 1
        )
        assert not target.exists()
        result = _sync_case(folder, [asset], xmp_only=True)
        assert result.as_dict()["exported_count"] == 1
        assert not result.downloaded_count and not asset.downloaded_versions
        assert not (folder / "photo.jpg").exists()
        with create_photo_sync_state(Path(result.state_path)) as state:
            assert not list(state.iter_resources())
        assert (
            _sync_case(folder, [asset], xmp_only=True).items[0].reason
            == "already-current"
        )
        target.write_bytes(b"edited")
        duplicate = DummyAsset("other", "PHOTO.jpg")
        result = _sync_case(folder, [asset, duplicate], xmp_only=True)
        assert [item.reason for item in result.items] == [
            "xmp-conflict",
            "path-conflict",
        ]
        assert target.read_bytes() == b"edited"


def test_xmp_missing_record_and_redirect() -> None:
    """Do not publish empty sidecars or follow redirected destinations."""
    with _review_temp() as folder:
        asset = DummyAsset("empty", "empty.jpg", asset_record={"fields": {}})
        assert (
            _sync_case(folder, [asset], xmp_only=True).items[0].reason
            == "missing-metadata"
        )
        (folder / "empty.jpg.xmp").symlink_to(folder / "other")
        assert (
            _sync_case(folder, [asset], xmp_only=True).items[0].reason
            == "xmp-export-failed"
        )


@pytest.mark.parametrize(
    ("value", "expected"), [(3, True), ("3", False), (None, False)]
)
def test_photo_screenshot_subtype(value: Any, expected: bool) -> None:
    """Only numeric screenshot subtypes count."""
    record = CKRecord.model_validate({
        "recordName": "a",
        "recordType": "CPLAsset",
        "fields": {},
    })
    asset = PhotoAsset(cast(PhotosService, None), record, record)
    with patch.object(
        asset, "_asset_record", {"fields": {"assetSubtypeV2": {"value": value}}}
    ):
        assert asset.is_screenshot is expected


def test_xmp_invalid_xml_and_publication_race() -> None:
    """Validate metadata before writing and verify after exclusive publication."""
    with _review_temp() as folder:
        asset = _live_sync_asset()
        with patch.object(materialize_module, "_xmp_bytes", return_value=b"<bad>"):
            assert (
                _sync_case(folder, [asset], xmp_only=True).items[0].reason
                == "missing-metadata"
            )
        with patch.object(sync_module, "write_xmp_sidecar"):
            assert (
                _sync_case(folder, [asset], xmp_only=True).items[0].reason
                == "xmp-conflict"
            )
        assert not _sync_case(
            folder, [asset], xmp_only=True, skip_live_photos=True
        ).items
        assert not asset.downloaded_versions
        assert not (folder / "live.jpg.xmp").exists()


def test_selection_identity() -> None:
    """Equivalent patterns share state while new destinations stay isolated."""
    with _review_temp() as folder:
        original = PhotoSyncOptions(folder)
        assert not original.selection_payload()
        selected = PhotoSyncOptions(folder, include_filename=("*.JPG", "*.png"))
        reordered = PhotoSyncOptions(
            folder, include_filename=("*.png", "*.jpg", "*.jpg")
        )
        assert selected.target_key() == reordered.target_key()
        assert (
            len({
                original.target_key(),
                selected.target_key(),
                PhotoSyncOptions(folder, xmp_only=True).target_key(),
                PhotoSyncOptions(folder, video_directory="Films").target_key(),
            })
            == 4
        )


def test_metadata_export_uses_mapped_original_name() -> None:
    """The XMP stem follows the media name even if the URL has expired."""
    with _review_temp() as folder:
        asset = DummyAsset("a", "photo.jpeg")
        asset.resources["original"].filename = "photo.JPG"
        asset.resources["original"].url = None
        with patch.object(
            sync_module, "verified_xmp_sidecar", return_value=False
        ) as verify:
            result = _sync_case(folder, [asset], xmp_only=True)
            assert result.exported_count == 1
            assert result.items[0].path == "photo.JPG.xmp"
            assert (
                _sync_case(folder, [asset], xmp_only=True).items[0].reason
                == "already-current"
            )
            verify.assert_not_called()
        assert not asset.downloaded_versions


def test_latest_counts_filtered_assets_without_reading_past_limit() -> None:
    """A complete Live Photo counts once and later assets are not fetched."""
    with _review_temp() as folder:
        movie = DummyAsset("movie", "movie.mov", item_type="movie")
        screen = DummyAsset("screen", "screen.jpg")
        live = _live_sync_asset()
        ignored = DummyAsset("ignored", "ignored.png")
        still = DummyAsset("still", "still.jpg")
        older = DummyAsset("older", "older.jpg")
        visited: list[str] = []
        count_checks: list[bool] = []

        class CountingAlbum(DummyAlbum):
            """Expose the exact consumption of the ranked feed."""

            @property
            def photos(self) -> Iterator[DummyAsset]:
                for asset in super().photos:
                    visited.append(asset.id)
                    yield asset

            def __len__(self) -> int:
                count_checks.append(True)
                return len(self._assets)

        album = CountingAlbum(
            "All Photos", [movie, screen, live, ignored, still, older]
        )
        service = DummyService(album, cursor="cursor")
        with patch.object(screen, "is_screenshot", True, create=True):
            result = run_photo_sync(
                service,
                PhotoSyncOptions(
                    folder,
                    latest=2,
                    skip_screenshots=True,
                    include_filename=("*.jpg",),
                    dry_run=True,
                ),
            )
        assert not count_checks
        assert visited == ["movie", "screen", "live", "ignored", "still"]
        assert [item.asset_id for item in result.items] == ["live", "live", "still"]
        assert result.listed_count == 3
        assert not any(asset.downloaded_versions for asset in [live, still, older])


def test_latest_named_albums_rank_unique_assets_by_added_date() -> None:
    """Rank the whole union, not the first album or the capture date."""
    with _review_temp() as folder:
        base = datetime(2026, 1, 1, tzinfo=timezone.utc)
        oldest = DummyAsset("old", "old.jpg", added_date=base)
        tie_a = DummyAsset("a", "a.jpg", added_date=base + timedelta(days=1))
        tie_b = DummyAsset("b", "b.jpg", added_date=base + timedelta(days=1))
        newest = DummyAsset(
            "new",
            "new.jpg",
            asset_date=base - timedelta(days=100),
            added_date=base + timedelta(days=2),
        )
        first = DummyAlbum("First", [oldest, tie_a, newest])
        second = DummyAlbum("Second", [tie_b, newest, oldest])
        service = DummyService(first, cursor="cursor")
        service.libraries["root"].albums.append(second)
        result = run_photo_sync(
            service,
            PhotoSyncOptions(
                folder, albums=("Second", "First"), latest=2, dry_run=True
            ),
        )
        assert [item.asset_id for item in result.items] == ["new", "b"]


def test_latest_unordered_feed_does_not_guess_addition_dates() -> None:
    """An unavailable recorded addition timestamp cannot be ranked."""
    with _review_temp() as folder:
        unknown = DummyAsset("unknown", "unknown.jpg", added_days_ago=100)
        unknown.added_date = None
        older = DummyAsset("older", "older.jpg", added_days_ago=10)
        newer = DummyAsset("newer", "newer.jpg", added_days_ago=1)
        with patch.object(DummyLibrary, "recently_added", None):
            result = _sync_case(folder, [older, unknown, newer], latest=1, recent=5)
        assert [(item.asset_id, item.reason) for item in result.items] == [
            ("unknown", "unknown-added-date"),
            ("newer", None),
        ]
        assert newer.downloaded_versions == ["original"]
        assert not unknown.downloaded_versions and not older.downloaded_versions
        with SQLitePhotoSyncState(Path(result.state_path)) as state:
            assert state.get_sync_cursor() is None


def test_latest_applies_date_and_media_filters_first() -> None:
    """Combine the rolling days bound and capture window with the count."""
    with _review_temp() as folder:
        now = datetime.now(timezone.utc)
        movie = DummyAsset("movie", "movie.mov", item_type="movie")
        live = _live_sync_asset()
        missing = DummyAsset("missing", "missing.jpg")
        missing.asset_date = None
        stale = DummyAsset(
            "stale", "stale.jpg", asset_date=now, added_date=now - timedelta(days=40)
        )
        narrow = DummyAsset(
            "narrow", "narrow.jpg", asset_date=now - timedelta(days=40), added_date=now
        )
        accepted = DummyAsset("accepted", "accepted.jpg")
        result = _sync_case(
            folder,
            [movie, live, missing, stale, narrow, accepted],
            latest=1,
            recent=10,
            since=now - timedelta(days=2),
            skip_videos=True,
            skip_live_photos=True,
        )
        assert [item.asset_id for item in result.items] == ["missing", "accepted"]
        assert result.items[0].reason == "unknown-capture-date"
        assert result.downloaded_count == 1
        assert accepted.downloaded_versions == ["original"]


def test_latest_missing_resource_does_not_backfill() -> None:
    """Selecting an asset is independent of whether it can be downloaded."""
    with _review_temp() as folder:
        missing = DummyAsset("missing", "missing.jpg", resources={})
        older = DummyAsset("older", "older.jpg")
        result = _sync_case(folder, [missing, older], latest=1)
        assert [item.asset_id for item in result.items] == ["missing"]
        assert result.items[0].reason == "missing-resource-metadata"
        assert not older.downloaded_versions


def test_latest_reselects_window_without_advancing_inventory_cursor() -> None:
    """A rolling top N revisits the feed and never removes older local exports."""
    with _review_temp() as folder:
        first = DummyAsset("first", "first.jpg")
        second = DummyAsset("second", "second.jpg")
        options = PhotoSyncOptions(folder, latest=1)
        assert (
            len({
                options.target_key(),
                PhotoSyncOptions(folder, latest=2).target_key(),
                PhotoSyncOptions(folder).target_key(),
            })
            == 3
        )
        result = _sync_case(folder, [first], latest=1)
        assert result.downloaded_count == 1
        result = _sync_case(folder, [second, first], latest=1)
        assert not result.short_circuited and result.downloaded_count == 1
        assert (folder / "first.jpg").is_file() and (folder / "second.jpg").is_file()
        with SQLitePhotoSyncState(Path(result.state_path)) as state:
            assert state.get_sync_cursor() is None
            assert state.resource_count() == 2


def test_latest_exhausted_short_feed_reports_incomplete() -> None:
    """A real inventory count mismatch is distinct from an intentional cutoff."""
    with _review_temp() as folder:

        class ShortAlbum(DummyAlbum):
            """Advertise more records than the feed yields."""

            def __len__(self) -> int:
                return 3

        album = ShortAlbum("All Photos", [DummyAsset("one", "one.jpg")])
        result = run_photo_sync(
            DummyService(album, cursor="cursor"), PhotoSyncOptions(folder, latest=2)
        )
        assert result.downloaded_count == 1
        assert result.items[-1].reason == "incomplete-album-scan"
        with SQLitePhotoSyncState(Path(result.state_path)) as state:
            assert state.get_sync_cursor() is None


def test_latest_xmp_only_counts_assets() -> None:
    """Metadata-only export uses the same rank limit without fetching media."""
    with _review_temp() as folder:
        assets = [DummyAsset("one", "one.jpg"), DummyAsset("two", "two.jpg")]
        result = _sync_case(folder, assets, latest=1, xmp_only=True)
        assert result.as_dict()["exported_count"] == 1
        assert (folder / "one.jpg.xmp").is_file()
        assert not (folder / "two.jpg.xmp").exists()
        assert not any(asset.downloaded_versions for asset in assets)


@pytest.mark.parametrize(
    "settings",
    [
        {"latest": 0},
        {"latest": -1},
        {"latest": True},
        {"latest": 2.5},
        {"latest": 1, "until_found": 1},
        {"latest": 1, "auto_delete": True},
        {"latest": 1, "keep_icloud_recent_days": 0},
    ],
)
def test_latest_invalid_options_rejected_before_io(settings: dict[str, Any]) -> None:
    """The count must be positive and cannot authorize destructive cleanup."""
    with _review_temp() as folder:
        destination = folder / "not-created"
        with pytest.raises(PhotosServiceException):
            run_photo_sync(None, PhotoSyncOptions(destination, **settings))
        assert not destination.exists()


def test_latest_ranked_paging_stops_after_needed_pages(mock_photo_album: Any) -> None:
    """Use actual ADDED index paging without requesting another trailing window."""
    assets = [DummyAsset(str(i), f"{i}.jpg") for i in range(6)]
    mock_photo_album._page_size = 2
    mock_photo_album._list_type = ListTypeEnum.ADDED
    mock_photo_album._direction = DirectionEnum.DESCENDING
    service = DummyService(mock_photo_album, cursor="cursor")
    with (
        _review_temp() as folder,
        patch.object(mock_photo_album, "_get_len") as count,
        patch.object(
            mock_photo_album,
            "_get_photos_at",
            side_effect=[assets[1::-1], assets[3:1:-1], assets[5:3:-1]],
        ) as pages,
    ):
        result = run_photo_sync(
            service, PhotoSyncOptions(folder, latest=3, dry_run=True)
        )
        assert [item.asset_id for item in result.items] == ["0", "1", "2"]
        assert [call.args[0] for call in pages.call_args_list] == [1, 3]
        count.assert_not_called()


def test_latest_accepts_large_count_and_uses_server_rank_without_timestamp() -> None:
    """An addition rank is sufficient without a timestamp or a days filter."""
    with _review_temp() as folder:
        asset = DummyAsset("one", "one.jpg")
        asset.added_date = None
        result = _sync_case(folder, [asset], latest=10**30, dry_run=True)
        assert [item.asset_id for item in result.items] == ["one"]
        assert result.listed_count == 1


def test_external_photo_roots_and_preview() -> None:
    """Route media and metadata to their roots without creating anything in preview."""
    with _review_temp() as folder:
        folder = folder.resolve()
        main, videos, screens, motion = (
            folder / name for name in ("photos", "videos", "screens", "motion")
        )
        live = _live_sync_asset()
        movie = DummyAsset("movie", "Film.MOV", item_type="movie")
        screenshot = DummyAsset("screen", "Screen.png")
        settings: dict[str, Any] = {
            "video_root": videos,
            "screenshot_root": screens,
            "live_photo_root": motion,
            "video_directory": "Films",
            "folder_structure": "all",
            "xmp_sidecar": True,
        }
        with patch.object(screenshot, "is_screenshot", True, create=True):
            assets = [live, movie, screenshot]
            preview = _sync_case(main, assets, dry_run=True, **settings)
            expected = {
                "all/live.jpg",
                str(motion / "all/live.mov"),
                str(videos / "Films/all/Film.MOV"),
                str(screens / "all/Screen.png"),
            }
            assert {item.path for item in preview.items} == expected
            assert not list(folder.iterdir())
            result = _sync_case(main, assets, **settings)
            assert result.downloaded_count == 4
            assert {item.path for item in result.items} == expected
            for locator in expected:
                assert (main / locator).is_file()
            assert (screens / "all/Screen.png.xmp").is_file()
            for root in (main, videos, screens, motion):
                assert (root / ".pyicloud-state/paths.sqlite3").is_file()
            with create_photo_sync_state(
                videos / ".pyicloud-state/paths.sqlite3"
            ) as registry:
                claims = list(registry.iter_resources())
                assert [claim.relative_path for claim in claims] == [
                    "Films/all/Film.MOV"
                ]
                assert claims[0].asset_id == "films/all/film.mov"
            repeated = _sync_case(main, assets, **settings)
            assert repeated.downloaded_count == 0
            assert repeated.skipped_count == 4


def test_external_photo_root_shared_ownership() -> None:
    """A missing file's registry claim also protects against other sync targets."""
    with _review_temp() as folder:
        folder = folder.resolve()
        root = folder / "movies"
        movie = DummyAsset("first", "film.mov", item_type="movie")
        first = _sync_case(folder / "first", [movie], video_root=root)
        assert first.downloaded_count == 1
        path = root / "film.mov"
        path.unlink()
        asset = DummyAsset("second", "film.mov", item_type="movie")
        second = _sync_case(root, [asset])
        assert second.downloaded_count == 1
        assert second.items[0].path != path.name
        assert not path.exists()
        again = _sync_case(folder / "first", [movie], video_root=root)
        assert again.downloaded_count == 1
        assert path.read_bytes() == b"first:original"
        assert (root / second.items[0].path).read_bytes() == b"second:original"


@pytest.mark.parametrize(
    "case",
    [
        "relative",
        "main",
        "nested",
        "parent",
        "alias",
        "state",
        "reserved",
        "delete",
        "retention",
    ],
)
def test_external_photo_root_invalid_options(case: str) -> None:
    """Reject ambiguous namespaces and destructive custom routes before any IO."""
    with _review_temp() as folder:
        folder = folder.resolve()
        main, movies, state = folder / "photos", folder / "movies", folder / "state"
        options: dict[str, Any] = {"video_root": movies, "state_dir": state}
        if case == "relative":
            options["video_root"] = Path("movies")
        elif case == "main":
            options["video_root"] = main
        elif case == "nested":
            options["video_root"] = main / "movies"
        elif case == "parent":
            options["video_root"] = folder
        elif case == "alias":
            options["screenshot_root"] = folder / "MOVIES" / "nested"
        elif case == "state":
            options["video_root"] = state
        elif case == "reserved":
            options["video_root"] = folder / ".PYICLOUD-STATE" / "movies"
        elif case == "delete":
            options["auto_delete"] = True
        else:
            options["keep_icloud_recent_days"] = 1
        with pytest.raises(PhotosServiceException):
            _sync_case(main, [], **options)
        assert not list(folder.iterdir())


def test_external_photo_roots_lock_order_and_busy_writer() -> None:
    """Shared roots are locked only once, and all locks precede state writes."""
    with _review_temp() as folder:
        folder = folder.resolve()
        main, external = folder / "z-photos", folder / "a-motion"
        options: dict[str, Any] = {"video_root": external, "live_photo_root": external}
        recorded: list[tuple[str, Path]] = []

        @contextmanager
        def logging_lock(path: Path) -> Generator[None, None, None]:
            with lock_photo_destination(path):
                recorded.append(("enter", path))
                try:
                    yield
                finally:
                    recorded.append(("exit", path))

        with (
            lock_photo_destination(main),
            patch.object(sync_module, "lock_photo_destination", logging_lock),
            pytest.raises(PhotosServiceException, match="destination lock"),
        ):
            _sync_case(main, [], **options)
        assert recorded == [("enter", external), ("exit", external)]
        assert not (external / ".pyicloud-state/paths.sqlite3").exists()
        assert not (main / ".pyicloud-state/paths.sqlite3").exists()
        recorded.clear()
        with patch.object(sync_module, "lock_photo_destination", logging_lock):
            _sync_case(main, [], **options)
        assert recorded == [
            ("enter", external),
            ("enter", main),
            ("exit", main),
            ("exit", external),
        ]


@pytest.mark.parametrize("redirect", ["directory", "registry", "lock"])
def test_external_photo_root_redirected_state(redirect: str) -> None:
    """Refuse symlinked lock and registry files before opening any root."""
    with _review_temp() as folder:
        folder = folder.resolve()
        main, external = folder / "main", folder / "external"
        destination = folder / "outside"
        destination.mkdir()
        state = external / ".pyicloud-state"
        external.mkdir()
        if redirect == "directory":
            state.symlink_to(destination, target_is_directory=True)
        else:
            state.mkdir()
            name = "writer.sqlite3" if redirect == "lock" else "paths.sqlite3"
            (state / name).symlink_to(destination / name)
        with pytest.raises(
            PhotosServiceException, match="redirected destination sync state"
        ):
            _sync_case(main, [], video_root=external, dry_run=True)
        assert not main.exists()
        assert not list(destination.iterdir())


def test_external_photo_root_xmp_only() -> None:
    """Metadata-only movie export does not download media or create a claim."""
    with _review_temp() as folder:
        folder = folder.resolve()
        main, external = folder / "main", folder / "videos"
        asset = DummyAsset("movie", "film.mov", item_type="movie")
        result = _sync_case(main, [asset], video_root=external, xmp_only=True)
        assert result.exported_count == 1
        assert result.items[0].path == str(external / "film.mov.xmp")
        assert (external / "film.mov.xmp").is_file()
        assert not (external / "film.mov").exists()
        assert not asset.downloaded_versions
        with create_photo_sync_state(
            external / ".pyicloud-state/paths.sqlite3"
        ) as registry:
            assert not list(registry.iter_resources())


@pytest.mark.parametrize(
    "relative", ["../escaped.mov", ".pyicloud-state/paths.sqlite3", ""]
)
def test_external_photo_root_invalid_manifest_locator(relative: str) -> None:
    """Manifest paths are validated inside the selected namespace."""
    with _review_temp() as folder:
        folder = folder.resolve()
        roots = sync_module._destination_roots(
            PhotoSyncOptions(folder / "main", video_root=folder / "videos")
        )
        with pytest.raises(PhotosServiceException):
            sync_module._destination_target(
                roots, str(folder / "videos") + "/" + relative
            )
        with pytest.raises(PhotosServiceException, match="outside configured"):
            sync_module._destination_target(roots, str(folder / "outside.mov"))


def test_external_photo_root_alias_and_redirected_path() -> None:
    """Canonical root aliases share a registry, but a redirected child is unsafe."""
    with _review_temp() as folder:
        folder = folder.resolve()
        main, videos, alias = folder / "main", folder / "videos", folder / "alias"
        videos.mkdir()
        alias.symlink_to(videos, target_is_directory=True)
        options = PhotoSyncOptions(main, video_root=videos, live_photo_root=alias)
        roots = sync_module._destination_roots(options)
        assert roots.external == (videos,)
        assert (
            options.target_key()
            == PhotoSyncOptions(
                main, video_root=videos, live_photo_root=videos
            ).target_key()
        )
        (videos / "route").symlink_to(folder, target_is_directory=True)
        movie = DummyAsset("movie", "film.mov", item_type="movie")
        result = _sync_case(main, [movie], video_root=alias, video_directory="route")
        assert not result.downloaded_count
        assert not (folder / "film.mov").exists()
        assert result.items[0].reason == "unsafe-path"


def test_external_photo_root_publication_is_local() -> None:
    """Stage each payload in its own destination, never link between roots."""
    with _review_temp() as folder:
        folder = folder.resolve()
        main, videos = folder / "main", folder / "videos"
        image = DummyAsset("still", "still.jpg")
        movie = DummyAsset("movie", "movie.mov", item_type="movie")
        real_link = os.link

        def local_link(source: str | Path, destination: str | Path) -> None:
            assert Path(source).parent == Path(destination).parent
            real_link(source, destination)

        with patch.object(os, "link", side_effect=local_link):
            result = _sync_case(main, [image, movie], video_root=videos)
        assert result.downloaded_count == 2
        assert (main / "still.jpg").read_bytes() == b"still:original"
        assert (videos / "movie.mov").read_bytes() == b"movie:original"


def test_external_photo_root_invalid_or_changed_directory() -> None:
    """Invalid or changed destinations must not resolve to an unrelated directory."""
    with _review_temp() as folder:
        folder = folder.resolve()
        main, root = folder / "main", folder / "root"
        root.write_bytes(b"file")
        with pytest.raises(PhotosServiceException, match="Invalid or redirected"):
            _sync_case(main, [], video_root=root)
        root.unlink()
        root.mkdir()
        roots = sync_module._destination_roots(PhotoSyncOptions(main, video_root=root))
        with pytest.raises(PhotosServiceException, match="non-canonical"):
            sync_module._destination_target(roots, str(root) + "//film.mov")
        with (
            patch.object(Path, "resolve", side_effect=RuntimeError("root loop")),
            pytest.raises(PhotosServiceException, match="Cannot resolve"),
        ):
            sync_module._destination_roots(PhotoSyncOptions(main, video_root=root))
        root.rmdir()
        root.symlink_to(folder, target_is_directory=True)
        with pytest.raises(
            PhotosServiceException, match="redirected Photos destination root"
        ):
            sync_module._destination_target(roots, str(root / "film.mov"))


def test_external_photo_root_revoked_claim_requires_new_name() -> None:
    """A same-byte replacement without this root's claim is not adopted as current."""
    with _review_temp() as folder:
        folder = folder.resolve()
        main, root = folder / "photos", folder / "movies"
        movie = DummyAsset("movie", "film.mov", item_type="movie")
        assert _sync_case(main, [movie], video_root=root).downloaded_count == 1
        path = root / "film.mov"
        with create_photo_sync_state(
            root / ".pyicloud-state/paths.sqlite3"
        ) as registry:
            registry.delete_resource("film.mov", "path")
        result = _sync_case(main, [movie], video_root=root)
        assert result.downloaded_count == 1
        assert result.items[0].path != str(path)
        assert path.read_bytes() == b"movie:original"


@pytest.mark.parametrize("kind", ["state-file", "registry-directory", "lock-directory"])
def test_external_photo_root_invalid_state_type(kind: str) -> None:
    """A state path must not be a file in place of a directory or vice versa."""
    with _review_temp() as folder:
        folder = folder.resolve()
        root = folder / "movies"
        root.mkdir()
        state = root / ".pyicloud-state"
        if kind == "state-file":
            state.write_bytes(b"untouched")
        else:
            state.mkdir()
            (
                state
                / (
                    "paths.sqlite3"
                    if kind == "registry-directory"
                    else "writer.sqlite3"
                )
            ).mkdir()
        with pytest.raises(
            PhotosServiceException, match="Invalid Photos destination sync state"
        ):
            _sync_case(folder / "main", [], video_root=root)
        assert not (folder / "main").exists()


def test_windows_destination_locator() -> None:
    """Preserve native drive and UNC namespaces, not POSIX-only absolute tests."""
    main = cast(Path, PureWindowsPath("C:/photos"))
    movies = cast(Path, PureWindowsPath("D:/movies"))
    motion = cast(Path, PureWindowsPath("//server/share/motion"))
    roots = DestinationRoots(main, (movies, motion))
    with (
        patch("pyicloud.services.photos._destinations.Path", PureWindowsPath),
        patch(
            "pyicloud.services.photos._destinations._resolve_root",
            side_effect=lambda path: path,
        ),
    ):
        assert roots.location("D:/movies/film.mov") == (movies, "film.mov")
        assert roots.location("//server/share/motion/live.mov") == (motion, "live.mov")
        assert roots.location("still.jpg") == (main, "still.jpg")
        with pytest.raises(PhotosServiceException, match="drive-relative"):
            roots.location("D:film.mov")


def test_external_photo_root_publication_failure_preserves_completed_file() -> None:
    """A failed publication on one root leaves already published media intact."""
    with _review_temp() as folder:
        folder = folder.resolve()
        main, videos = folder / "main", folder / "videos"
        image = DummyAsset("still", "still.jpg")
        movie = DummyAsset("movie", "movie.mov", item_type="movie")
        real_link = os.link

        def fail_movie(source: str | Path, destination: str | Path) -> None:
            if Path(destination).parent == videos:
                raise OSError(errno.EXDEV, "simulated publication failure")
            real_link(source, destination)

        with (
            patch.object(os, "link", side_effect=fail_movie),
            pytest.raises(PhotosServiceException, match="requires hard-link support"),
        ):
            _sync_case(main, [image, movie], video_root=videos)
        assert (main / "still.jpg").read_bytes() == b"still:original"
        assert not (videos / "movie.mov").exists()
        assert not list(videos.glob(".pyicloud-sync-*"))
        with create_photo_sync_state(
            PhotoSyncOptions(main, video_root=videos).state_path()
        ) as state:
            assert state.get_sync_cursor() is None
        recovered = _sync_case(main, [image, movie], video_root=videos)
        assert recovered.downloaded_count == 1
        assert (videos / "movie.mov").read_bytes() == b"movie:original"
