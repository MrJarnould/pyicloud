"""Regression tests for Photos rendition selection."""

from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from pyicloud.services.photos.exceptions import PhotosServiceException
from pyicloud.services.photos.models import PhotoResource
from pyicloud.services.photos.state import SQLitePhotoSyncState
from pyicloud.services.photos.sync import PhotoSyncOptions, validate_photo_sync_options
from tests.services.test_photos_sync import (
    DummyAsset,
    _edited_live,
    _live_sync_asset,
    _review_temp,
    _sync_case,
)


def _add(asset: DummyAsset, key: str, *, filename: str = "live.jpg") -> None:
    asset.resources[key] = PhotoResource(
        key,
        filename,
        f"https://example.invalid/{key}",
        len(f"{asset.id}:{key}"),
        "public.jpeg",
        key,
    )


def test_multi_exact_and_stable_paths() -> None:
    """Distinct actual resources get distinct stable paths."""
    with _review_temp() as folder:
        asset = _live_sync_asset()
        for key in ("medium", "thumb"):
            _add(asset, key)
        _add(asset, "medium_video", filename="live.mov")
        settings: dict[str, Any] = {
            "sizes": ("thumb", "medium", "original", "medium"),
            "live_photo_sizes": ("medium", "original"),
            "strict_size": True,
        }
        first = _sync_case(folder, [asset], **settings)
        assert first.complete
        assert asset.downloaded_versions == [
            "original",
            "medium",
            "thumb",
            "original_video",
            "medium_video",
        ]
        paths = {item.path for item in first.items}
        assert paths == {
            "live.jpg",
            "live-medium.jpg",
            "live-thumb.jpg",
            "live.mov",
            "live-medium.mov",
        }
        for item in first.items:
            assert item.requested_keys == (item.resource_key,)
            assert (
                folder / item.path
            ).read_bytes() == f"live:{item.resource_key}".encode()
        again = _sync_case(folder, [asset], "next", **settings)
        assert again.complete
        assert again.downloaded_count == 0
        assert {item.path for item in again.items} == paths


def test_fallback_deduplicates_and_is_incomplete() -> None:
    """Fallbacks remain distinguishable and never advance the scan cursor."""
    with _review_temp() as folder:
        asset = DummyAsset("a", "a.jpg")
        result = _sync_case(folder, [asset], sizes=("medium", "thumb"))
        assert not result.complete
        with SQLitePhotoSyncState(Path(result.state_path)) as state:
            assert state.get_sync_cursor() is None
        assert asset.downloaded_versions == ["original"]
        assert result.items[0].resource_key == "original"
        assert result.items[0].requested_keys == ("medium", "thumb")


def test_strict_missing_with_available_original() -> None:
    """Strict requests never silently substitute a different rendition."""
    with _review_temp() as folder:
        asset = _live_sync_asset()
        result = _sync_case(
            folder,
            [asset],
            sizes=("original", "thumb"),
            live_photo_sizes=("original", "medium"),
            strict_size=True,
        )
        assert not result.complete
        assert result.failed_count == 2
        assert asset.downloaded_versions == ["original", "original_video"]
        assert {
            item.resource_key for item in result.items if item.action == "failed"
        } == {"thumb", "medium_video"}


def test_strict_absent_and_explicit_alternative() -> None:
    """Neither an absent alternative nor a strict absent size downloads an original."""
    with _review_temp() as folder:
        asset = DummyAsset("a", "a.jpg")
        strict = _sync_case(folder, [asset], size="thumb", strict_size=True)
        assert strict.failed_count == 1
        alternative = _sync_case(folder, [asset], size="alternative")
        assert alternative.skipped_count == 1
        assert alternative.items[0].reason == "rendition-unavailable"
        assert not asset.downloaded_versions


def test_skip_motion_not_standalone_movies() -> None:
    """The companion-only skip option leaves standalone movies eligible."""
    with _review_temp() as folder:
        live = _live_sync_asset()
        movie = DummyAsset("movie", "video.mov", item_type="movie")
        result = _sync_case(folder, [live, movie], skip_live_photo_videos=True)
        assert result.complete
        assert live.downloaded_versions == movie.downloaded_versions == ["original"]


def test_raw_alignment_reports_actual_resource() -> None:
    """The aligned original slot retains the real resource's identity."""
    with _review_temp() as folder:
        asset = DummyAsset("a", "a.jpg")
        _add(asset, "alternative", filename="a.dng")
        asset.resources["alternative"].type = "com.adobe.raw-image"
        result = _sync_case(
            folder, [asset], size="original", align_raw="original", strict_size=True
        )
        assert result.complete
        assert result.items[0].requested_keys == ("original",)
        assert result.items[0].resource_key == "alternative"


def test_edited_pair_independent_and_strict() -> None:
    """Ordinary companion quality is independent of the edited pair."""
    with _review_temp() as folder:
        asset = _edited_live()
        _add(asset, "medium_video", filename="medium.mov")
        result = _sync_case(
            folder, [asset], size="both", live_photo_size="medium", strict_size=True
        )
        assert result.complete
        assert asset.downloaded_versions == [
            "original",
            "medium_video",
            "adjusted",
            "adjusted_video",
        ]


def test_strict_edited_only_and_optional_both() -> None:
    """An unedited asset fails adjusted-only but is valid for both."""
    with _review_temp() as folder:
        asset = _live_sync_asset()
        result = _sync_case(folder, [asset], size="adjusted", strict_size=True)
        assert result.failed_count == 2
        assert not asset.downloaded_versions
        result = _sync_case(folder, [asset], size="both", strict_size=True)
        assert result.complete
        assert asset.downloaded_versions == ["original", "original_video"]


def test_missing_edit_motion_fallback() -> None:
    """A missing edited companion cannot be labelled as an edited video."""
    with _review_temp() as folder:
        asset = _edited_live()
        del asset.resources["adjusted_video"]
        result = _sync_case(folder, [asset], size="both")
        assert not result.complete
        assert asset.downloaded_versions == ["original", "original_video", "adjusted"]
        motion = next(
            item for item in result.items if item.resource_key == "original_video"
        )
        assert motion.requested_keys == ("original_video", "adjusted_video")


def test_rendition_option_identity_and_safety() -> None:
    """Order and duplicates do not affect target identity; deletion is forbidden."""
    with _review_temp() as folder:
        options = PhotoSyncOptions(directory=folder, sizes=("thumb", "original"))
        assert (
            options.target_payload()
            == replace(options, sizes=("original", "thumb", "thumb")).target_payload()
        )
        for changed in (
            replace(options, auto_delete=True),
            replace(options, keep_icloud_recent_days=1),
            replace(options, xmp_only=True),
            replace(options, size="medium"),
            replace(options, sizes=("bad",)),
            replace(options, live_photo_sizes=("bad",)),
            replace(options, sizes=("adjusted",), align_raw="original"),
        ):
            with pytest.raises(PhotosServiceException):
                validate_photo_sync_options(changed)


def test_fallback_does_not_trigger_until_found() -> None:
    """A current fallback is not a current requested quality."""
    with _review_temp() as folder:
        first = DummyAsset("first", "first.jpg")
        second = DummyAsset("second", "second.jpg")
        settings: dict[str, Any] = {"sizes": ("original", "medium"), "until_found": 1}
        _sync_case(folder, [first], **settings)
        result = _sync_case(folder, [first, second], **settings)
        assert not result.complete
        assert second.downloaded_versions == ["original"]


def test_metadata_indicates_incomplete_edit() -> None:
    """Both includes a known edit even when no download token is accessible."""
    with _review_temp() as folder:

        class EditWithoutToken(DummyAsset):
            """Asset with edit metadata but no download token."""

            has_adjusted_components = True

        asset = EditWithoutToken(
            "live",
            "live.jpg",
            is_live_photo=True,
            resources=_live_sync_asset().resources,
        )
        result = _sync_case(folder, [asset], size="both", strict_size=True)
        assert result.failed_count == 2
        assert asset.downloaded_versions == ["original", "original_video"]
