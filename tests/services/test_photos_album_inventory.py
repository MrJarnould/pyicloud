"""Album inventory integrity and acknowledged-creation cache regressions."""

# pylint: disable=protected-access

from typing import Any
from unittest.mock import MagicMock, PropertyMock, patch

import pytest

from pyicloud.common.cloudkit import CKErrorItem, CKQueryResponse
from pyicloud.services.photos import PhotoSyncOptions, watch_photo_sync
from pyicloud.services.photos.constants import AlbumTypeEnum
from pyicloud.services.photos.exceptions import PhotosApiError, PhotosServiceException
from pyicloud.services.photos.service import AlbumContainer, PhotoAlbum
from tests.services.test_photos_sync import DummyAsset, _review_temp
from tests.test_cov_photos_cloudkit_service import _b64, _raw_library


def _album(name: str, *, folder: bool = False, **fields: Any) -> dict[str, Any]:
    return {
        "recordName": name,
        "recordType": "CPLAlbum",
        "fields": {
            "albumNameEnc": {"type": "STRING", "value": _b64(name)},
            "albumType": {
                "type": "INT64",
                "value": AlbumTypeEnum.FOLDER.value
                if folder
                else AlbumTypeEnum.ALBUM.value,
            },
            **fields,
        },
    }


def _library(typed: bool, pages: list[dict[str, Any]]) -> tuple[Any, Any]:
    if typed:
        client = MagicMock()
        client.query.side_effect = [
            CKQueryResponse.model_validate(page) for page in pages
        ]
        return _raw_library(client=client, session=object()), client.query
    session = MagicMock()
    session.post.return_value.json.side_effect = pages
    return _raw_library(session=session), session.post


@pytest.mark.parametrize("typed", [False, True])
@pytest.mark.parametrize("markers", [("a", "a"), ("a", "b", "a")])
def test_album_pagination_rejects_repeated_cursor(
    typed: bool, markers: tuple[str, ...]
) -> None:
    """A repeated marker aborts immediately, even after other markers."""
    library, request = _library(
        typed, [{"records": [], "continuationMarker": mark} for mark in markers]
    )
    old = AlbumContainer()
    library._albums = old
    with pytest.raises(PhotosApiError, match="repeated album inventory cursor"):
        library.refresh_albums()
    assert request.call_count == len(markers)
    assert library.albums is old


@pytest.mark.parametrize("typed", [False, True])
def test_album_inventory_accepts_overlapping_queries_and_scoped_markers(
    typed: bool,
) -> None:
    """An identical child listed with its parent and at root is queried once."""
    parent = _album("Parent", folder=True)
    child = _album("Child", folder=True, parentId={"type": "STRING", "value": "Parent"})
    leaf = _album("Leaf", parentId={"type": "STRING", "value": "Child"})
    library, request = _library(
        typed,
        [
            {"records": [parent], "continuationMarker": "next"},
            {"records": [child]},
            {"records": [], "continuationMarker": "next"},
            {"records": [child]},
            {"records": [leaf]},
        ],
    )
    library.SMART_ALBUMS = {}
    catalog = library.refresh_albums()
    assert [album.id for album in catalog] == ["Parent", "Child", "Leaf"]
    assert catalog.find("Parent/Child/Leaf") is catalog["Leaf"]
    assert request.call_count == 5


@pytest.mark.parametrize("typed", [False, True])
@pytest.mark.parametrize("cycle", ["self", "two-folders", "declared"])
def test_album_inventory_rejects_folder_cycles(typed: bool, cycle: str) -> None:
    """Traversal cannot follow a cyclic folder hierarchy indefinitely."""
    a = _album("a", folder=True)
    b = _album("b", folder=True)
    if cycle == "self":
        pages = [{"records": [a]}, {"records": [a]}]
    elif cycle == "two-folders":
        pages = [{"records": [a]}, {"records": [b]}, {"records": [a]}]
    else:
        a["fields"]["parentId"] = {"type": "STRING", "value": "b"}
        b["fields"]["parentId"] = {"type": "STRING", "value": "a"}
        pages = [{"records": [a, b]}, {"records": []}, {"records": []}]
    library, request = _library(typed, pages)
    with pytest.raises(PhotosApiError, match="Cyclic"):
        library.refresh_albums()
    assert request.call_count == len(pages)


@pytest.mark.parametrize("typed", [False, True])
@pytest.mark.parametrize("case", ["duplicate", "changed", "parents", "smart-id"])
def test_album_inventory_rejects_inconsistent_identities(
    typed: bool, case: str
) -> None:
    """Never silently overwrite conflicting album identities during selection."""
    a = _album("a", folder=True)
    b = _album("b", folder=True)
    if case == "duplicate":
        pages = [{"records": [a, a]}]
        error = "Repeated"
    elif case == "changed":
        pages = [
            {"records": [a, b]},
            {
                "records": [
                    _album(
                        "b", albumNameEnc={"type": "STRING", "value": _b64("changed")}
                    )
                ]
            },
        ]
        error = "Conflicting Photos album records"
    elif case == "parents":
        child = _album("child", folder=True)
        pages = [
            {"records": [a, b]},
            {"records": [child]},
            {"records": []},
            {"records": [child]},
        ]
        error = "Conflicting Photos album folder parents"
    else:
        pages = [{"records": [_album("Favorites")]}]
        error = "smart album ID"
    library, request = _library(typed, pages)
    with pytest.raises(PhotosApiError, match=error):
        library.refresh_albums()
    assert request.call_count == len(pages)


@pytest.mark.parametrize(
    "response",
    [
        {},
        {"serverErrorCode": "INTERNAL_ERROR", "records": []},
        {"records": [{"serverErrorCode": "INTERNAL_ERROR"}]},
        {"records": [{"fields": {}}]},
        {"records": [], "continuationMarker": 123},
        {"records": [{"recordName": ""}]},
    ],
)
def test_legacy_album_inventory_rejects_malformed_pages(
    response: dict[str, Any],
) -> None:
    """Errors and malformed pages cannot look like empty successful listings."""
    library, request = _library(False, [response])
    with pytest.raises(PhotosApiError):
        library.refresh_albums()
    request.assert_called_once()


def test_typed_album_inventory_rejects_record_errors() -> None:
    """A typed per-record failure invalidates the entire catalog."""
    client = MagicMock()
    client.query.return_value = CKQueryResponse(
        records=[CKErrorItem(serverErrorCode="INTERNAL_ERROR")]
    )
    library = _raw_library(client=client, session=object())
    with pytest.raises(PhotosApiError, match="album inventory record"):
        library.refresh_albums()


@pytest.mark.parametrize("typed", [False, True])
def test_deleted_folder_does_not_trigger_child_fetch(typed: bool) -> None:
    """A deleted folder should not contribute orphaned child albums."""
    deleted = _album("gone", folder=True, isDeleted={"type": "INT64", "value": 1})
    library, request = _library(typed, [{"records": [deleted]}])
    assert library.refresh_albums().get("gone") is None
    request.assert_called_once()


def test_pending_creation_visible_until_explicit_refresh() -> None:
    """An unlisted acknowledgement is visible locally but unusable as fresh evidence."""
    library, _ = _library(True, [{"records": []}, {"records": []}])
    album = library._convert_record_to_album(_album("created"))
    library._cache_created_album(album)
    assert library.albums.get("created") is album
    assert library.refresh_albums().get("created") is None
    assert library.albums.get("created") is None
    assert not library._pending_albums


def test_observed_creation_retires_pending_record() -> None:
    """Server metadata replaces an optimistic creation even on first cache fill."""
    record = _album("created")
    library, _ = _library(True, [{"records": [record]}, {"records": []}])
    album = library._convert_record_to_album(record)
    library._cache_created_album(album)
    assert library.albums.get("created") is not album
    assert not library._pending_albums
    assert library.refresh_albums().get("created") is None


def test_watch_stops_when_created_album_disappears() -> None:
    """An acknowledgement must not resurrect a deleted selection in watch mode."""
    record = _album("created")
    library, request = _library(True, [{"records": [record]}, {"records": []}])
    album = library._convert_record_to_album(record)
    library._cache_created_album(album)
    service = MagicMock()
    service.params = {"dsid": "test-account"}
    service.libraries = {"root": library}
    asset = DummyAsset("a", "a.jpg")
    with (
        _review_temp() as folder,
        patch.object(library, "sync_cursor", return_value="same"),
        patch.object(PhotoAlbum, "photos", new_callable=PropertyMock) as photos,
        patch.object(PhotoAlbum, "_get_len", return_value=1),
    ):
        photos.side_effect = lambda: iter([asset])
        watch = watch_photo_sync(
            service,
            PhotoSyncOptions(folder, albums=("created",)),
            interval_seconds=1,
            iterations=2,
            sleep_fn=lambda _: None,
        )
        first = next(watch)
        assert first.album_ids == ["created"]
        assert first.downloaded_count == 1
        with pytest.raises(PhotosServiceException, match="No album"):
            next(watch)
        assert request.call_count == 2
        assert photos.call_count == 1
        assert asset.downloaded_versions == ["original"]


def test_failed_refresh_leaves_pending_creation_and_token_intact() -> None:
    """A partial inventory never replaces the cached catalog or cursor."""
    record = _album("created")
    library, request = _library(
        True,
        [
            {"records": [], "syncToken": "partial", "continuationMarker": "next"},
            {"records": [], "syncToken": "newer", "continuationMarker": "next"},
        ],
    )
    album = library._convert_record_to_album(record)
    library._albums = AlbumContainer()
    library._cache_created_album(album)
    library.current_sync_token = "previous"
    with pytest.raises(PhotosApiError, match="repeated album inventory cursor"):
        library.refresh_albums()
    assert library.albums.get("created") is album
    assert library._pending_albums["created"] is album
    assert library.current_sync_token == "previous"
    assert request.call_count == 2


def test_completed_typed_inventory_preserves_last_observed_token() -> None:
    """Only a successful traversal publishes the last nonempty response token."""
    library, _ = _library(
        True,
        [
            {"records": [_album("folder", folder=True)], "syncToken": "first"},
            {"records": [], "syncToken": "last", "continuationMarker": "next"},
            {"records": []},
        ],
    )
    assert library.refresh_albums().get("folder") is not None
    assert library.current_sync_token == "last"


def test_legacy_album_tombstone_and_null_marker() -> None:
    """An explicit tombstone is not a live album, and null ends pagination."""
    library, request = _library(
        False,
        [
            {
                "records": [{"recordName": "gone", "deleted": True}],
                "continuationMarker": None,
            }
        ],
    )
    assert library.refresh_albums().get("gone") is None
    request.assert_called_once()


@pytest.mark.parametrize("typed", [False, True])
def test_album_pagination_rejects_repeated_record_before_next_page(typed: bool) -> None:
    """Changing markers cannot disguise a loop that yields the same album."""
    album = _album("x")
    library, request = _library(
        typed,
        [
            {"records": [album], "continuationMarker": "first"},
            {"records": [album], "continuationMarker": "second"},
            {"records": []},
        ],
    )
    with pytest.raises(PhotosApiError, match="Repeated or missing album record"):
        library.refresh_albums()
    assert request.call_count == 2


@pytest.mark.parametrize("typed", [False, True])
def test_album_inventory_rejects_live_record_and_tombstone(typed: bool) -> None:
    """An overlapping query cannot retain an album another query marked deleted."""
    folder = _album("folder", folder=True)
    child = _album("child")
    library, request = _library(
        typed,
        [
            {"records": [folder, child]},
            {"records": [{"recordName": "child", "deleted": True}]},
        ],
    )
    with pytest.raises(PhotosApiError, match="Conflicting Photos album records"):
        library.refresh_albums()
    assert request.call_count == 2


def test_typed_deleted_record_is_excluded() -> None:
    """A full typed record can also carry a top-level deletion marker."""
    record = _album("gone")
    record["deleted"] = True
    library, _ = _library(True, [{"records": [record]}])
    assert library.refresh_albums().get("gone") is None
