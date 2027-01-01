"""Independent per-album early stopping without duplicate export."""

from collections.abc import Iterator
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, cast
from unittest.mock import patch

import pytest

from pyicloud.services.photos import PhotoSyncOptions, run_photo_sync, watch_photo_sync
from pyicloud.services.photos.exceptions import PhotosServiceException
from pyicloud.services.photos.service import AlbumContainer, BasePhotoAlbum
from pyicloud.services.photos.state import SQLitePhotoSyncState
from tests.services.test_photos_sync import (
    DummyAlbum,
    DummyAsset,
    DummyService,
    _live_sync_asset,
    _review_temp,
)


class CountedAlbum(DummyAlbum):
    """Report a distinct expected inventory and record actual traversal."""

    def __init__(
        self, name: str, assets: list[DummyAsset], expected: int | None = None
    ) -> None:
        super().__init__(name, assets)
        self.id = f"album-{name}"
        self.expected = expected
        self.assets = assets
        self.visited: list[str] = []

    def __len__(self) -> int:
        return len(self.assets) if self.expected is None else self.expected

    @property
    def photos(self) -> Iterator[DummyAsset]:
        """Record precisely which assets were requested by the caller."""
        self.visited.clear()
        for asset in self.assets:
            self.visited.append(asset.id)
            yield asset


def _service(*albums: CountedAlbum, cursor: str = "stable") -> DummyService:
    service = DummyService(albums[0], cursor=cursor)
    service.libraries["root"].albums.extend(albums[1:])
    return service


def _uncommitted(state_path: str) -> None:
    with SQLitePhotoSyncState(Path(state_path)) as state:
        assert state.get_sync_cursor() is None


@pytest.mark.parametrize("reverse", [False, True])
def test_until_found_visits_later_album(reverse: bool) -> None:
    """A current first album cannot suppress new assets in another album."""
    with _review_temp() as folder:
        first = CountedAlbum("First", [DummyAsset("a", "a.jpg")])
        second = CountedAlbum("Second", [])
        names = ("Second", "First") if reverse else ("First", "Second")
        options = PhotoSyncOptions(folder, albums=names)
        run_photo_sync(_service(first, second), options)
        first.assets.append(DummyAsset("past-bound", "past.jpg"))
        second.assets.append(DummyAsset("new", "new.jpg"))
        bounded = replace(options, until_found=1)
        result = run_photo_sync(_service(first, second, cursor="new"), bounded)
        assert result.status == "bounded" and result.completion_reason == "until-found"
        assert not result.complete and not result.cursor_committed
        assert first.visited == ["a"] and second.visited == ["new"]
        assert (folder / "new.jpg").exists() and not (folder / "past.jpg").exists()
        assert result.downloaded_count == 1
        assert result.as_dict()["bounded_albums"] == [
            {
                "name": "First",
                "album_id": first.id,
                "observed_count": 1,
                "consecutive_current": 1,
            }
        ]
        _uncommitted(result.state_path)


def test_empty_first_album_does_not_stop_later_work() -> None:
    """An empty valid album is exhausted, not a threshold or an error."""
    with _review_temp() as folder:
        first = CountedAlbum("First", [])
        second = CountedAlbum("Second", [DummyAsset("new", "new.jpg")])
        options = PhotoSyncOptions(folder, albums=("First", "Second"), until_found=1)
        result = run_photo_sync(_service(first, second), options)
        assert result.status == "complete" and result.downloaded_count == 1
        assert not result.bounded_albums and not result.incomplete_albums
        assert not result.cursor_committed
        _uncommitted(result.state_path)


def test_threshold_does_not_carry_between_albums() -> None:
    """Two one-asset albums cannot collectively satisfy a threshold of two."""
    with _review_temp() as folder:
        first = CountedAlbum("First", [DummyAsset("a", "a.jpg")])
        second = CountedAlbum("Second", [DummyAsset("b", "b.jpg")])
        options = PhotoSyncOptions(folder, albums=("First", "Second"))
        run_photo_sync(_service(first, second), options)
        second.assets.append(DummyAsset("tail", "tail.jpg"))
        result = run_photo_sync(
            _service(first, second), replace(options, until_found=2)
        )
        assert not result.bounded_albums and result.status == "complete"
        assert second.visited == ["b", "tail"] and (folder / "tail.jpg").exists()
        assert not result.cursor_committed


def test_overlapping_current_assets_count_once_per_album() -> None:
    """Each album may use the same verified current asset without a duplicate export."""
    with _review_temp() as folder:
        same_date = datetime(2026, 12, 1, tzinfo=timezone.utc)
        common = DummyAsset("common", "common.jpg", asset_date=same_date)
        first = CountedAlbum(
            "First", [common, DummyAsset("a", "a.jpg", asset_date=same_date)]
        )
        second = CountedAlbum(
            "Second", [common, DummyAsset("b", "b.jpg", asset_date=same_date)]
        )
        options = PhotoSyncOptions(folder, albums=("First", "Second"))
        run_photo_sync(_service(first, second), options)
        first.assets.append(DummyAsset("tail-a", "tail-a.jpg", asset_date=same_date))
        second.assets.append(DummyAsset("tail-b", "tail-b.jpg", asset_date=same_date))
        result = run_photo_sync(
            _service(first, second), replace(options, until_found=2)
        )
        assert result.status == "bounded" and not result.downloaded_count
        assert first.visited == ["common", "a"] and second.visited == ["common", "b"]
        assert [
            (stop.name, stop.consecutive_current) for stop in result.bounded_albums
        ] == [("First", 2), ("Second", 2)]
        assert [item.asset_id for item in result.items].count("common") == 1
        assert (
            not (folder / "tail-a.jpg").exists()
            and not (folder / "tail-b.jpg").exists()
        )


@pytest.mark.parametrize("repair", ["new", "image", "motion"])
def test_overlapping_new_or_repaired_asset_does_not_trigger_stop(repair: str) -> None:
    """Reusing a successful transfer is not evidence that it was already current."""
    with _review_temp() as folder:
        common = (
            _live_sync_asset()
            if repair == "motion"
            else DummyAsset("common", "common.jpg")
        )
        first = CountedAlbum("First", [common])
        second = CountedAlbum("Second", [common])
        options = PhotoSyncOptions(folder, albums=("First", "Second"))
        if repair != "new":
            run_photo_sync(_service(first, second), options)
            (folder / ("live.mov" if repair == "motion" else "common.jpg")).unlink()
        second.assets.append(DummyAsset("later", "later.jpg"))
        result = run_photo_sync(
            _service(first, second), replace(options, until_found=1)
        )
        assert result.status == "complete" and not result.bounded_albums
        assert second.visited == [common.id, "later"]
        assert (folder / "later.jpg").exists()
        assert result.downloaded_count == 2


@pytest.mark.parametrize("filter_kind", ["filename", "video", "date", "recent"])
def test_excluded_assets_do_not_break_album_threshold(filter_kind: str) -> None:
    """Selection exclusions do not count as current or reset eligible progress."""
    with _review_temp() as folder:
        common = DummyAsset(
            "exclude",
            "exclude.jpg",
            item_type="movie" if filter_kind == "video" else "image",
            added_days_ago=40,
        )
        current_a = DummyAsset("a", "a.jpg")
        current_b = DummyAsset("b", "b.jpg")
        first = CountedAlbum("First", [current_a, common, current_b])
        second = CountedAlbum("Second", [current_a, common, current_b])
        selections: dict[str, dict[str, Any]] = {
            "filename": {"exclude_filename": ("exclude.jpg",)},
            "video": {"skip_videos": True},
            "date": {"since": datetime.now(timezone.utc).date()},
            "recent": {"recent": 1},
        }
        options = PhotoSyncOptions(
            folder, albums=("First", "Second"), **selections[filter_kind]
        )
        run_photo_sync(_service(first, second), options)
        first.assets.append(DummyAsset("tail-a", "tail-a.jpg"))
        second.assets.append(DummyAsset("tail-b", "tail-b.jpg"))
        result = run_photo_sync(
            _service(first, second), replace(options, until_found=2)
        )
        assert result.status == "bounded" and not result.downloaded_count
        assert [stop.observed_count for stop in result.bounded_albums] == [3, 3]
        assert not common.downloaded_versions and not (folder / "tail-b.jpg").exists()


def test_incomplete_later_album_overrides_first_album_stop() -> None:
    """A later short inventory remains an unsuccessful run with album diagnostics."""
    with _review_temp() as folder:
        first = CountedAlbum("First", [DummyAsset("a", "a.jpg")])
        second = CountedAlbum("Second", [])
        options = PhotoSyncOptions(folder, albums=("First", "Second"))
        run_photo_sync(_service(first, second), options)
        second.assets.append(DummyAsset("new", "new.jpg"))
        second.expected = 2
        bounded = replace(options, until_found=1)
        result = run_photo_sync(_service(first, second), bounded)
        assert (
            result.status == "incomplete"
            and result.completion_reason == "incomplete-album-scan"
        )
        assert [stop.name for stop in result.bounded_albums] == ["First"]
        assert [issue.name for issue in result.incomplete_albums] == ["Second"]
        assert result.incomplete_albums[0].observed_count == 1
        assert not result.cursor_committed and (folder / "new.jpg").exists()
        _uncommitted(result.state_path)


@pytest.mark.parametrize("conflict", [False, True])
def test_xmp_repair_or_conflict_cannot_count_as_current(conflict: bool) -> None:
    """Missing or invalid sidecars cannot stop either album."""
    with _review_temp() as folder:
        common = DummyAsset("common", "common.jpg")
        first = CountedAlbum("First", [common])
        second = CountedAlbum("Second", [common])
        options = PhotoSyncOptions(folder, albums=("First", "Second"), xmp_sidecar=True)
        run_photo_sync(_service(first, second), options)
        sidecar = folder / "common.jpg.xmp"
        if conflict:
            sidecar.write_bytes(b"unowned metadata")
        else:
            sidecar.unlink()
        second.assets.append(DummyAsset("later", "later.jpg"))
        result = run_photo_sync(
            _service(first, second), replace(options, until_found=1)
        )
        assert result.status == ("incomplete" if conflict else "complete")
        assert not result.bounded_albums and (folder / "later.jpg").exists()
        if conflict:
            assert sidecar.read_bytes() == b"unowned metadata"
        else:
            assert sidecar.exists()


def test_preview_preserves_state_and_visits_second_album() -> None:
    """A preview uses independent bounds without writing planned media or state."""
    with _review_temp() as folder:
        first = CountedAlbum("First", [DummyAsset("a", "a.jpg")])
        second = CountedAlbum("Second", [])
        options = PhotoSyncOptions(folder, albums=("First", "Second"))
        baseline = run_photo_sync(_service(first, second), options)
        second.assets.append(DummyAsset("later", "later.jpg"))
        state_path = Path(baseline.state_path)
        state_before = state_path.read_bytes()
        result = run_photo_sync(
            _service(first, second, cursor="new"),
            replace(options, until_found=1, dry_run=True),
        )
        assert result.status == "bounded" and result.preview
        assert result.listed_count == 1 and not result.cursor_committed
        assert not (folder / "later.jpg").exists()
        assert result.state_path == baseline.state_path
        assert state_path.read_bytes() == state_before


def test_watch_repeats_independent_album_stops() -> None:
    """A new asset in a later album during watch is still picked up."""
    with _review_temp() as folder:
        first = CountedAlbum("First", [DummyAsset("a", "a.jpg")])
        second = CountedAlbum("Second", [])
        options = PhotoSyncOptions(folder, albums=("First", "Second"))
        service = _service(first, second)
        run_photo_sync(service, options)

        def add_later_asset(_: float) -> None:
            second.assets.append(DummyAsset("later", "later.jpg"))

        results = list(
            watch_photo_sync(
                service,
                replace(options, until_found=1),
                interval_seconds=1,
                iterations=2,
                sleep_fn=add_later_asset,
            )
        )
        assert [result.status for result in results] == ["bounded", "bounded"]
        assert [result.downloaded_count for result in results] == [0, 1]
        assert (folder / "later.jpg").exists()


def test_album_aliases_do_not_repeat_traversal() -> None:
    """Selecting the same album by name and full name counts it only once."""
    with _review_temp() as folder:
        first = CountedAlbum("First", [DummyAsset("a", "a.jpg")])
        service = _service(first)
        container = AlbumContainer(cast(list[BasePhotoAlbum], [first]))
        options = PhotoSyncOptions(folder, albums=("First", "/First"))
        with patch.object(service.libraries["root"], "albums", container):
            run_photo_sync(service, options)
            result = run_photo_sync(service, replace(options, until_found=1))
        assert len(result.bounded_albums) == 1
        assert result.status == "bounded"


def test_ambiguous_album_selection_rejected_before_export() -> None:
    """A matching name in two albums cannot silently select only one inventory."""
    with _review_temp() as folder:
        first = CountedAlbum("Duplicate", [DummyAsset("a", "a.jpg")])
        second = CountedAlbum("Duplicate", [DummyAsset("b", "b.jpg")])
        second.id = "different-id"
        service = _service(first, second)
        container = AlbumContainer(cast(list[BasePhotoAlbum], [first, second]))
        with (
            patch.object(service.libraries["root"], "albums", container),
            pytest.raises(PhotosServiceException, match="(?i)ambiguous|more than one"),
        ):
            run_photo_sync(
                service, PhotoSyncOptions(folder, albums=("Duplicate",), until_found=1)
            )
        assert not (folder / "a.jpg").exists() and not (folder / "b.jpg").exists()


def test_empty_album_selector_is_not_the_default_feed() -> None:
    """An explicitly empty selector must not broaden a bounded scan."""
    with _review_temp() as folder:
        first = CountedAlbum("First", [DummyAsset("a", "a.jpg")])
        with pytest.raises(PhotosServiceException):
            run_photo_sync(
                _service(first), PhotoSyncOptions(folder, albums=("",), until_found=1)
            )
        assert not first.visited and not (folder / "a.jpg").exists()


def test_overlapping_missing_live_resource_does_not_trigger_stop() -> None:
    """A missing remote motion resource is incomplete in both albums."""
    with _review_temp() as folder:
        common = _live_sync_asset()
        first = CountedAlbum("First", [common])
        second = CountedAlbum("Second", [common])
        options = PhotoSyncOptions(folder, albums=("First", "Second"))
        run_photo_sync(_service(first, second), options)
        del common.resources["original_video"]
        second.assets.append(DummyAsset("later", "later.jpg"))
        result = run_photo_sync(
            _service(first, second), replace(options, until_found=1)
        )
        assert result.status == "incomplete" and not result.bounded_albums
        assert second.visited == [common.id, "later"]
        assert (folder / "later.jpg").exists() and not result.cursor_committed
