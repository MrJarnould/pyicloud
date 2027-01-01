"""Regression tests for stable, unambiguous Photos album selection."""

from collections.abc import Iterator
from typing import cast
from unittest.mock import patch

import pytest

from pyicloud.services.photos import (
    PhotosServiceException,
    PhotoSyncOptions,
    PhotoSyncResult,
    run_photo_sync,
    watch_photo_sync,
)
from pyicloud.services.photos.service import AlbumContainer, BasePhotoAlbum
from tests.services.test_photos_sync import (
    DummyAlbum,
    DummyAsset,
    DummyLibrary,
    DummyService,
    _review_temp,
)


class SelectionAlbum(DummyAlbum):
    """Album with an independent record ID and display path."""

    def __init__(
        self,
        record_id: str,
        name: str,
        assets: list[DummyAsset],
        *,
        parent: str = "",
        folder: bool = False,
    ) -> None:
        super().__init__(name, assets)
        self.id = record_id
        self.fullname = f"{parent}/{name}"
        self.is_folder = folder


def _container(*albums: SelectionAlbum) -> AlbumContainer:
    return AlbumContainer([cast(BasePhotoAlbum, album) for album in albums])


class SelectionLibrary(DummyLibrary):
    """Library with independently refreshed album metadata."""

    def __init__(self, *albums: SelectionAlbum) -> None:
        super().__init__(albums[0], cursor="same")
        self.catalog = _container(*albums)
        self.zone_id = {"zoneName": "Primary", "ownerRecordName": "owner"}
        self.database_scope = "private"

    def refresh_albums(self) -> AlbumContainer:
        """Return the latest catalog, not the cached fixture."""
        return self.catalog


def _service(*albums: SelectionAlbum) -> tuple[DummyService, SelectionLibrary]:
    service = DummyService(albums[0], cursor="same")
    library = SelectionLibrary(*albums)
    service.libraries["root"] = library
    return service, library


def test_album_lookup_rejects_ambiguous_names_and_ids() -> None:
    """A smart-album ID can also be the name of a user album."""
    smart = SelectionAlbum("Favorites", "Favorites", [])
    custom = SelectionAlbum("custom", "Favorites", [], parent="/Trips")
    container = _container(smart, custom)
    with pytest.raises(PhotosServiceException, match="Ambiguous"):
        container.find("Favorites")
    assert "Favorites" in container
    assert "id:missing" not in container
    assert container.find("id:missing") is None
    assert container.find("id:Favorites") is cast(BasePhotoAlbum, smart)
    assert container.find("id:custom") is cast(BasePhotoAlbum, custom)
    assert container.find("custom") is cast(BasePhotoAlbum, custom)
    assert container.find("/Trips/Favorites") is cast(BasePhotoAlbum, custom)
    assert container["Favorites"] is cast(BasePhotoAlbum, smart)
    container.append(
        cast(BasePhotoAlbum, SelectionAlbum("other", "Favorites", [], parent="/Trips"))
    )
    with pytest.raises(PhotosServiceException, match="Ambiguous"):
        container.find("/Trips/Favorites")


@pytest.mark.parametrize("selector", ["Missing", "Folder", "Trip", ""])
def test_invalid_album_selection_has_no_local_or_remote_effects(selector: str) -> None:
    """One invalid selector aborts the whole operation before transfer."""
    asset = DummyAsset("a", "a.jpg")
    service, _ = _service(
        SelectionAlbum("valid", "Valid", [asset]),
        SelectionAlbum("folder", "Folder", [], folder=True),
        SelectionAlbum("first", "Trip", []),
        SelectionAlbum("second", "Trip", []),
    )
    with _review_temp() as folder:
        destination = folder / "out"
        with pytest.raises(PhotosServiceException):
            run_photo_sync(
                service,
                PhotoSyncOptions(
                    directory=destination,
                    albums=("Valid", selector),
                    keep_icloud_recent_days=0,
                ),
            )
        assert not destination.exists()
        assert not asset.downloaded_versions
        assert not asset.deleted


def test_album_aliases_rename_and_replacement_use_stable_state() -> None:
    """Name changes retain state; a replacement cannot inherit that state."""
    asset = DummyAsset("a", "a.jpg")
    album = SelectionAlbum("first", "Trip", [asset])
    service, library = _service(album)
    with _review_temp() as folder:
        options = PhotoSyncOptions(directory=folder, albums=("Trip", "id:first"))
        legacy = options.state_path()
        legacy.parent.mkdir()
        legacy.write_bytes(b"legacy")
        first = run_photo_sync(service, options)
        assert first.album_ids == ["first"]
        assert first.downloaded_count == 1
        assert legacy.read_bytes() == b"legacy"
        original = folder / first.items[0].path
        original_bytes = original.read_bytes()
        album.name = "Renamed"
        album.fullname = "/Folder/Renamed"
        renamed = run_photo_sync(
            service, PhotoSyncOptions(directory=folder, albums=("/Folder/Renamed",))
        )
        assert renamed.state_path == first.state_path
        assert renamed.short_circuited
        replacement_asset = DummyAsset("b", "a.jpg")
        library.catalog = _container(
            SelectionAlbum("second", "Trip", [replacement_asset])
        )
        second = run_photo_sync(
            service, PhotoSyncOptions(directory=folder, albums=("Trip",))
        )
        assert second.state_path != first.state_path
        assert second.album_ids == ["second"]
        assert second.downloaded_count == 1
        assert original.read_bytes() == original_bytes
        assert asset.downloaded_versions == ["original"]


def _watch(
    service: DummyService, options: PhotoSyncOptions
) -> Iterator[PhotoSyncResult]:
    return watch_photo_sync(
        service, options, interval_seconds=1, iterations=2, sleep_fn=lambda _: None
    )


def test_watch_pins_renamed_album_despite_reused_name() -> None:
    """Watch does not switch to a different album with the original name."""
    asset = DummyAsset("a", "a.jpg")
    other = DummyAsset("b", "b.jpg")
    album = SelectionAlbum("first", "Trip", [asset])
    service, library = _service(album)
    with _review_temp() as folder:
        watch = _watch(service, PhotoSyncOptions(directory=folder, albums=("Trip",)))
        first = next(watch)
        album.name = "Renamed"
        album.fullname = "/Renamed"
        library.catalog = _container(album, SelectionAlbum("second", "Trip", [other]))
        second = next(watch)
        assert second.state_path == first.state_path
        assert second.album_ids == ["first"]
        assert not other.downloaded_versions


@pytest.mark.parametrize("change", ["record", "zone"])
def test_watch_rejects_replaced_album_or_zone(change: str) -> None:
    """Even a matching display name or zone-local ID is insufficient."""
    album = SelectionAlbum("first", "Trip", [])
    service, library = _service(album)
    with _review_temp() as folder:
        watch = _watch(service, PhotoSyncOptions(directory=folder, albums=("Trip",)))
        next(watch)
        if change == "record":
            library.catalog = _container(SelectionAlbum("second", "Trip", []))
        else:
            library.zone_id["ownerRecordName"] = "another-owner"
        with pytest.raises(PhotosServiceException, match="No album|identity changed"):
            next(watch)


def test_album_selection_rejects_changed_cursor() -> None:
    """A concurrent catalog change prevents transfers against stale selection."""
    asset = DummyAsset("a", "a.jpg")
    service, library = _service(SelectionAlbum("first", "Trip", [asset]))
    with (
        _review_temp() as folder,
        patch.object(library, "sync_cursor", side_effect=["before", "after"]),
        pytest.raises(PhotosServiceException, match="inventory changed"),
    ):
        run_photo_sync(service, PhotoSyncOptions(directory=folder, albums=("Trip",)))
    assert not asset.downloaded_versions
