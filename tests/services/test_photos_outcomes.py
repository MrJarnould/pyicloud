"""Photos sync isolates failed renditions without authorizing cleanup."""

from collections.abc import Generator
import errno
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
from requests.exceptions import ConnectionError as TransferError
from requests.exceptions import (
    SSLError,
    Timeout,
)

from pyicloud.exceptions import (
    PyiCloudAPIResponseException,
    PyiCloudConnectionException,
)
from pyicloud.services.photos import (
    PhotoSyncOptions,
    run_photo_sync,
    watch_photo_sync,
)
from pyicloud.services.photos._sync_status import sync_status, sync_succeeded
from pyicloud.services.photos.exceptions import (
    PhotosApiError,
    PhotosAuthError,
    PhotosRateLimited,
    PhotosServiceException,
    PhotosTransferError,
    PhotosZoneNotFoundError,
)
from pyicloud.services.photos.models import PhotoResource
from pyicloud.services.photos.state import SQLitePhotoSyncState
from tests.services.test_photos_sync import (
    DummyAlbum,
    DummyAsset,
    DummyService,
    _review_temp,
)


def _assert_uncommitted(options: PhotoSyncOptions) -> None:
    with SQLitePhotoSyncState(options.state_path()) as state:
        assert state.get_sync_cursor() is None


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (PhotosApiError("secret", status=404), "download-unavailable"),
        (PhotosApiError("secret", status=410), "download-unavailable"),
        (PhotosApiError("secret", status=408), "download-interrupted"),
        (PhotosApiError("secret", status=503), "download-interrupted"),
        (PhotosTransferError("secret"), "download-response-invalid"),
        (TransferError("secret"), "download-interrupted"),
        (Timeout("secret"), "download-interrupted"),
        (PyiCloudConnectionException("secret"), "download-interrupted"),
        (PyiCloudAPIResponseException("secret", "502"), "download-interrupted"),
    ],
)
def test_resource_failure_continues_and_blocks_retention(
    error: Exception, reason: str
) -> None:
    """A later resource failure prevents deletion of even earlier verified media."""
    with _review_temp() as folder:
        first = DummyAsset("a", "a.jpg")
        broken = DummyAsset("b", "b.jpg")
        last = DummyAsset("c", "c.jpg")
        service = DummyService(
            DummyAlbum("all", [first, broken, last]), cursor="stable"
        )
        options = PhotoSyncOptions(folder, keep_icloud_recent_days=0)
        with patch.object(broken, "download", side_effect=error):
            result = run_photo_sync(service, options)
        assert not result.complete and result.completion_reason == "incomplete-work"
        assert result.downloaded_count == 2 and result.failed_count == 1
        assert not result.deleted_count
        assert not any(asset.deleted for asset in (first, broken, last))
        failure = next(item for item in result.items if item.action == "failed")
        assert failure.asset_id == "b" and failure.reason == reason
        assert "secret" not in str(result.as_dict())
        assert not (folder / "b.jpg").exists()
        _assert_uncommitted(options)
        with SQLitePhotoSyncState(options.state_path()) as state:
            assert state.get_resource("b", "original") is None


@pytest.mark.parametrize("kind", ["interrupt", "short", "long", "empty"])
def test_failed_stream_is_not_published(kind: str) -> None:
    """Validate stream length independently of the transport and close on failure."""
    closed: list[bool] = []

    class StreamingAsset(DummyAsset):
        """One synthetic interrupted or malformed stream."""

        def download_stream(
            self, version: str, *, resume_dir: Path | None = None
        ) -> Generator[bytes]:
            """Yield invalid data or fail midway."""
            del version, resume_dir
            try:
                if kind == "empty":
                    return
                yield b"abc"
                if kind == "interrupt":
                    raise PhotosTransferError("secret")
                if kind == "long":
                    yield b"oversized response"
            finally:
                closed.append(True)

    with _review_temp() as folder:
        asset = StreamingAsset("a", "a.jpg")
        next_asset = DummyAsset("b", "b.jpg")
        service = DummyService(DummyAlbum("all", [asset, next_asset]), cursor="stable")
        options = PhotoSyncOptions(folder)
        result = run_photo_sync(service, options)
        assert result.failed_count == 1 and result.downloaded_count == 1
        assert result.items[0].reason == (
            "download-response-invalid"
            if kind == "interrupt"
            else "invalid-download-size"
        )
        assert not (folder / "a.jpg").exists()
        assert not list(folder.glob(".pyicloud-sync-*"))
        assert closed == [True]
        _assert_uncommitted(options)


@pytest.mark.parametrize(
    "error",
    [
        PhotosAuthError("denied"),
        PhotosRateLimited("limited"),
        PhotosZoneNotFoundError("missing zone"),
        PhotosApiError("denied", status=403),
        PyiCloudAPIResponseException("denied", "401"),
        PhotosApiError("unknown"),
        SSLError("invalid certificate"),
        OSError(errno.ENOSPC, "disk full"),
        RuntimeError("unexpected"),
    ],
)
def test_global_failures_abort_without_skipping_to_next_asset(error: Exception) -> None:
    """Do not hide account, rate, zone, TLS, disk or programming failures."""
    with _review_temp() as folder:
        first = DummyAsset("a", "a.jpg")
        last = DummyAsset("b", "b.jpg")
        service = DummyService(DummyAlbum("all", [first, last]), cursor="stable")
        options = PhotoSyncOptions(folder, keep_icloud_recent_days=0)
        with (
            patch.object(first, "download", side_effect=error),
            pytest.raises(type(error)),
        ):
            run_photo_sync(service, options)
        assert not last.downloaded_versions and not last.deleted
        _assert_uncommitted(options)


def test_failed_revision_is_retried_on_watch() -> None:
    """A recoverable revision check cannot advance state; the next run repairs it."""
    with _review_temp() as folder:
        first = DummyAsset("a", "a.jpg")
        first.resources["original"].checksum = None
        service = DummyService(DummyAlbum("all", [first]), cursor="stable")
        options = PhotoSyncOptions(folder)
        assert run_photo_sync(service, options).complete
        service = DummyService(DummyAlbum("all", [first]), cursor="new")
        with patch.object(
            first,
            "download",
            side_effect=[PhotosApiError("failure", status=503), b"a:original"],
        ):
            results = list(
                watch_photo_sync(
                    service,
                    options,
                    interval_seconds=1,
                    iterations=2,
                    sleep_fn=lambda _: None,
                )
            )
        assert not results[0].complete and results[0].failed_count == 1
        assert results[1].complete and results[1].skipped_count == 1
        assert (folder / "a.jpg").read_bytes() == b"a:original"


@pytest.mark.parametrize(
    "error", [None, PhotosApiError("uncertain", status=500), PhotosApiError("unknown")]
)
def test_unconfirmed_mutation_stops_watch(error: Exception | None) -> None:
    """Never automatically repeat an uncertain remote mutation."""
    with _review_temp() as folder:
        first = DummyAsset("a", "a.jpg")
        last = DummyAsset("b", "b.jpg")
        service = DummyService(DummyAlbum("all", [first, last]), cursor="stable")
        options = PhotoSyncOptions(folder, keep_icloud_recent_days=0)
        with patch.object(
            first, "delete", return_value=False, side_effect=error
        ) as delete:
            sleep = Mock()
            results = list(
                watch_photo_sync(
                    service, options, interval_seconds=1, iterations=3, sleep_fn=sleep
                )
            )
        assert len(results) == 1 and not results[0].complete
        assert results[0].completion_reason == "remote-deletion-uncertain"
        assert results[0].failed_count == 1
        assert not results[0].deleted_count and not last.deleted
        assert (folder / "a.jpg").exists() and (folder / "b.jpg").exists()
        delete.assert_called_once()
        sleep.assert_not_called()
        _assert_uncommitted(options)


def test_until_found_is_not_a_failure() -> None:
    """Policy stopping is explicit but does not advance the completed cursor."""
    with _review_temp() as folder:
        first = DummyAsset("a", "a.jpg")
        service = DummyService(DummyAlbum("all", [first]), cursor="stable")
        options = PhotoSyncOptions(folder, until_found=1)
        run_photo_sync(service, options)
        result = run_photo_sync(service, options)
        assert result.completion_reason == "until-found"
        assert result.status == "bounded" and not result.cursor_committed
        assert not result.complete and not result.failed_count
        _assert_uncommitted(options)


def test_failed_download_blocks_local_cleanup() -> None:
    """A failed new resource cannot authorize removal of a stale local file."""
    with _review_temp() as folder:
        old = DummyAsset("old", "old.jpg")
        first = DummyService(DummyAlbum("all", [old]), cursor="stable")
        run_photo_sync(first, PhotoSyncOptions(folder))
        broken = DummyAsset("broken", "broken.jpg")
        second = DummyService(DummyAlbum("all", [broken]), cursor="new")
        with (
            patch.object(
                broken,
                "download",
                side_effect=PhotosApiError("unavailable", status=404),
            ),
            patch("pyicloud.services.photos.sync._cleanup_stale") as cleanup,
        ):
            result = run_photo_sync(second, PhotoSyncOptions(folder, auto_delete=True))
        cleanup.assert_not_called()
        assert not result.complete and result.failed_count == 1
        assert (folder / "old.jpg").exists()


def test_cursor_change_is_reported() -> None:
    """A changing remote token is distinct from a failed transfer."""
    with _review_temp() as folder:
        asset = DummyAsset("a", "a.jpg")
        service = DummyService(DummyAlbum("all", [asset]), cursor="stable")
        library = service.libraries["root"]
        with patch.object(library, "sync_cursor", side_effect=["start", "end"]):
            result = run_photo_sync(service, PhotoSyncOptions(folder))
        assert not result.complete and result.completion_reason == "inventory-changed"
        assert not result.failed_count


@pytest.mark.parametrize("repeat", [False, True])
def test_short_album_status_counts_distinct_assets(repeat: bool) -> None:
    """Incomplete scans with no transfer failures cannot report success."""

    class CountedAlbum(DummyAlbum):
        """Album reporting more assets than were returned."""

        def __len__(self) -> int:
            return 2

    with _review_temp() as folder:
        asset = DummyAsset("a", "a.jpg")
        album = CountedAlbum("all", [asset, asset] if repeat else [asset])
        service = DummyService(album, cursor="stable")
        options = PhotoSyncOptions(folder)
        result = run_photo_sync(service, options)
        assert result.status == "incomplete" and not result.failed_count
        assert result.completion_reason == "incomplete-album-scan"
        assert not result.cursor_committed
        assert result.as_dict()["incomplete_albums"] == [
            {
                "name": "all",
                "expected_count": 2,
                "observed_count": 1,
                "album_id": getattr(album, "id", None),
            }
        ]
        assert result.downloaded_count == 1
        _assert_uncommitted(options)


@pytest.mark.parametrize("empty", [False, True])
def test_complete_scan_cursor_and_preview(empty: bool) -> None:
    """Healthy empty and nonempty scans succeed; previews never commit."""

    class CountedAlbum(DummyAlbum):
        """Album with an accurate count."""

        def __len__(self) -> int:
            return 0 if empty else 1

    with _review_temp() as folder:
        assets = [] if empty else [DummyAsset("a", "a.jpg")]
        service = DummyService(CountedAlbum("all", assets), cursor="stable")
        preview = run_photo_sync(service, PhotoSyncOptions(folder, dry_run=True))
        assert preview.status == "complete" and preview.preview
        assert not preview.cursor_committed and not preview.incomplete_albums
        result = run_photo_sync(service, PhotoSyncOptions(folder))
        assert result.status == "complete" and result.cursor_committed
        assert not result.preview and not result.incomplete_albums
        if not empty:
            again = run_photo_sync(service, PhotoSyncOptions(folder))
            assert again.status == "complete" and again.short_circuited
            assert not again.cursor_committed


def test_until_found_with_unstable_cursor_is_incomplete() -> None:
    """An intentional early stop cannot hide an unstable inventory."""
    with _review_temp() as folder:
        asset = DummyAsset("a", "a.jpg")
        service = DummyService(DummyAlbum("all", [asset]), cursor="stable")
        options = PhotoSyncOptions(folder, until_found=1)
        run_photo_sync(service, options)
        with patch.object(
            service.libraries["root"], "sync_cursor", side_effect=["start", "end"]
        ):
            result = run_photo_sync(service, options)
        assert result.status == "incomplete"
        assert result.completion_reason == "inventory-changed"
        assert not result.cursor_committed
        _assert_uncommitted(options)


def test_allowed_quality_fallback_does_not_commit() -> None:
    """A requested thumbnail can use a non-strict fallback without completing state."""
    with _review_temp() as folder:
        asset = DummyAsset("a", "a.jpg")
        service = DummyService(DummyAlbum("all", [asset]), cursor="stable")
        options = PhotoSyncOptions(folder, size="thumb")
        result = run_photo_sync(service, options)
        assert (
            result.status == "deferred"
            and result.completion_reason == "rendition-fallback"
        )
        assert not result.complete and not result.cursor_committed
        _assert_uncommitted(options)


@pytest.mark.parametrize(
    ("complete", "reason", "failed", "expected"),
    [
        (True, None, 0, "complete"),
        (False, "until-found", 0, "bounded"),
        (True, "latest", 0, "bounded"),
        (False, "latest", 0, "incomplete"),
        (False, "retention-recheck", 0, "deferred"),
        (True, "awaiting-second-scan", 0, "deferred"),
        (True, "cleanup-deferred", 0, "deferred"),
        (False, "awaiting-second-scan", 0, "incomplete"),
        (False, "incomplete-work", 0, "incomplete"),
        (False, "until-found", 1, "failed"),
        (False, "remote-deletion-uncertain", 0, "uncertain"),
        (False, "remote-deletion-uncertain", 1, "uncertain"),
    ],
)
def test_sync_status_contract(
    complete: bool, reason: str | None, failed: int, expected: str
) -> None:
    """Only policy-compliant outcomes are successful."""
    status = sync_status(complete, reason, failed)
    assert status == expected
    assert sync_succeeded(status) == (expected in {"complete", "bounded", "deferred"})


@pytest.mark.parametrize("xmp_only", [False, True])
def test_unowned_sidecar_conflict_is_unsuccessful(xmp_only: bool) -> None:
    """A conflicting sidecar is incomplete even when the media are current."""
    with _review_temp() as folder:
        asset = DummyAsset("a", "a.jpg")
        service = DummyService(DummyAlbum("all", [asset]), cursor="stable")
        options = PhotoSyncOptions(folder, xmp_sidecar=not xmp_only, xmp_only=xmp_only)
        sidecar = folder / "a.jpg.xmp"
        sidecar.write_bytes(b"unowned metadata")
        result = run_photo_sync(service, options)
        assert result.status == "incomplete" and not result.cursor_committed
        assert sidecar.read_bytes() == b"unowned metadata"
        _assert_uncommitted(options)


@pytest.mark.parametrize("missing", ["original", "motion"])
def test_missing_original_is_not_permitted_fallback(missing: str) -> None:
    """A smaller image or absent Live Photo component cannot fulfill originals."""
    with _review_temp() as folder:
        asset = DummyAsset("a", "a.jpg", is_live_photo=missing == "motion")
        if missing == "original":
            asset.resources = {
                "thumb": PhotoResource(
                    key="thumb",
                    filename="a.jpg",
                    url="https://example.com/thumb",
                    size=len(b"a:thumb"),
                    type="public.jpeg",
                    checksum="checksum-a",
                )
            }
        result = run_photo_sync(
            DummyService(DummyAlbum("all", [asset]), cursor="stable"),
            PhotoSyncOptions(folder),
        )
        assert result.status == "incomplete" and not result.cursor_committed
        assert not result.failed_count


def test_incomplete_album_precedes_intentional_stop() -> None:
    """An earlier count mismatch takes precedence over reaching the threshold."""

    class EmptyPartialAlbum(DummyAlbum):
        """One promised asset was not returned."""

        def __len__(self) -> int:
            return 1

    with _review_temp() as folder:
        first = EmptyPartialAlbum("first", [])
        second = DummyAlbum("second", [DummyAsset("a", "a.jpg")])
        service = DummyService(first, cursor="stable")
        service.libraries["root"].albums.append(second)
        options = PhotoSyncOptions(folder, albums=("first", "second"), until_found=1)
        run_photo_sync(service, options)
        result = run_photo_sync(service, options)
        assert result.status == "incomplete"
        assert result.completion_reason == "incomplete-album-scan"
        assert not result.cursor_committed and not result.failed_count


def test_missing_selected_album_prevents_early_stop() -> None:
    """Resolve the whole selection before processing any selected album."""
    with _review_temp() as folder:
        asset = DummyAsset("a", "a.jpg")
        service = DummyService(DummyAlbum("first", [asset]), cursor="stable")
        options = PhotoSyncOptions(folder, albums=("first", "missing"), until_found=1)
        with pytest.raises(PhotosServiceException):
            run_photo_sync(service, options)
        assert not asset.downloaded_versions
