"""Verify adoption of existing files without granting cleanup authority."""

from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock, patch

import pytest

from pyicloud.services.photos import (
    PhotosServiceException,
    PhotoSyncOptions,
    adopt_photo_mirror,
    run_photo_sync,
)
from pyicloud.services.photos.recovery import shared_cleanup
from pyicloud.services.photos.state import SQLitePhotoSyncState
from tests.services.test_photos_recovery import Inventory
from tests.services.test_photos_sync import DummyAsset, _live_sync_asset, _review_temp


def _mirror(
    folder: Path, assets: list[DummyAsset], *, shared: bool = True
) -> tuple[Any, PhotoSyncOptions, Any]:
    key = "shared:SharedSync-test" if shared else "root"
    options = PhotoSyncOptions(folder, library=key)
    album = Inventory("Library", assets)
    album.count = len(assets)
    library = SimpleNamespace(
        scope="shared-library" if shared else "private",
        zone_id={
            "zoneName": "SharedSync-test" if shared else "PrimarySync",
            "ownerRecordName": "owner",
        },
        database_scope="shared" if shared else "private",
        indexing_state="FINISHED",
        all=album,
        sync_cursor=Mock(return_value="stable"),
        service=SimpleNamespace(private_primary_zone=None),
    )
    service = SimpleNamespace(params={"dsid": "account"}, libraries={key: library})
    return service, options, library


@pytest.mark.parametrize("shared", [True, False])
def test_adopt_verified_pair(shared: bool) -> None:
    """Preview is read-only and the next sync reuses both protected files."""
    with _review_temp() as folder:
        asset = _live_sync_asset()
        service, options, _ = _mirror(folder, [asset], shared=shared)
        for key, resource in asset.resources.items():
            resource.file_checksum = "token"
            (folder / resource.filename).write_bytes(f"live:{key}".encode())
        before = {path: path.read_bytes() for path in folder.iterdir()}
        assert [row.status for row in adopt_photo_mirror(service, options)] == [
            "verified",
            "verified",
        ]
        assert before == {path: path.read_bytes() for path in folder.iterdir()}
        assert [
            row.status for row in adopt_photo_mirror(service, options, apply=True)
        ] == ["adopted", "adopted"]
        with SQLitePhotoSyncState(options.state_path()) as state:
            assert state.get_sync_cursor() is None
            entries = list(state.iter_resources())
            assert len(entries) == 2
            assert all(
                row.archived and row.local_digest == row.source_digest
                for row in entries
            )
        assert [row.status for row in adopt_photo_mirror(service, options)] == [
            "tracked",
            "tracked",
        ]
        result = run_photo_sync(service, options)
        assert result.downloaded_count == 0
        assert result.skipped_count == 2
        assert len(asset.downloaded_versions) == 4
        assert all(path.read_bytes() == data for path, data in before.items())


@pytest.mark.parametrize(
    ("case", "status"),
    [
        ("missing", "missing"),
        ("mismatch", "content-mismatch"),
        ("short", "protected"),
        ("symlink", "protected"),
        ("hardlink", "protected"),
        ("unavailable", "unavailable"),
        ("duplicate", "ambiguous"),
    ],
)
def test_adoption_refuses_unverified_paths(case: str, status: str) -> None:
    """Never claim mismatching, unavailable, linked or ambiguous files."""
    with _review_temp() as folder:
        asset = DummyAsset("a", "photo.jpg")
        assets = [asset]
        target = folder / "photo.jpg"
        if case == "symlink":
            other = folder / "other.jpg"
            other.write_bytes(b"a:original")
            target.symlink_to(other)
        elif case == "hardlink":
            other = folder / "other.jpg"
            other.write_bytes(b"a:original")
            target.hardlink_to(other)
        elif case != "missing":
            target.write_bytes(
                b"x:original"
                if case == "mismatch"
                else b"x"
                if case == "short"
                else b"a:original"
            )
        if case == "unavailable":
            asset.resources["original"].url = None
        if case == "duplicate":
            assets.append(DummyAsset("b", "PHOTO.jpg"))
        service, options, _ = _mirror(folder, assets)
        assert {
            row.status for row in adopt_photo_mirror(service, options, apply=True)
        } == {status}
        with SQLitePhotoSyncState(options.state_path()) as state:
            assert not list(state.iter_resources())


@pytest.mark.parametrize(
    "case",
    [
        "count",
        "duplicates",
        "cursor",
        "index",
        "owner",
        "account",
        "resource",
        "options",
        "state",
    ],
)
def test_adoption_requires_complete_bound_inventory(case: str) -> None:
    """Reject ambiguous scopes and incomplete inventories before claiming media."""
    with _review_temp() as folder:
        asset = DummyAsset("a", "photo.jpg")
        service, options, library = _mirror(folder, [asset])
        target = folder / "photo.jpg"
        target.write_bytes(b"a:original")
        if case == "count":
            library.all.count = 2
        elif case == "duplicates":
            library.all = Inventory("Library", [asset, asset])
            library.all.count = 2
        elif case == "cursor":
            library.sync_cursor.side_effect = ["first", "second"]
        elif case == "index":
            library.indexing_state = "UNKNOWN"
        elif case == "owner":
            del library.zone_id["ownerRecordName"]
        elif case == "account":
            service.params.clear()
        elif case == "resource":
            asset.resources["original"].key = "medium"
        elif case == "options":
            options = replace(options, dry_run=True)
        else:
            (folder / ".pyicloud-state").symlink_to(folder)
        with pytest.raises(PhotosServiceException):
            adopt_photo_mirror(service, options, apply=True)
        assert target.read_bytes() == b"a:original"


def test_failed_adoption_can_be_retried() -> None:
    """A failed scan leaves no claims but retains the new account binding."""
    with _review_temp() as folder:
        asset = DummyAsset("a", "photo.jpg")
        service, options, library = _mirror(folder, [asset])
        (folder / "photo.jpg").write_bytes(b"a:original")
        library.sync_cursor.return_value = None
        with pytest.raises(PhotosServiceException):
            adopt_photo_mirror(service, options, apply=True)
        library.sync_cursor.return_value = "stable"
        assert adopt_photo_mirror(service, options, apply=True)[0].status == "adopted"
        service.params["dsid"] = "different"
        with pytest.raises(PhotosServiceException, match="different account"):
            adopt_photo_mirror(service, options)


@pytest.mark.parametrize(
    "chunks", [[b"a:", b"original"], [b"a:"], [b"a:original!"], None]
)
def test_remote_stream_length(chunks: list[bytes] | None) -> None:
    """Only complete streams can establish an adoption claim."""
    with _review_temp() as folder:
        asset = DummyAsset("a", "photo.jpg")
        service, options, _ = _mirror(folder, [asset])
        (folder / "photo.jpg").write_bytes(b"a:original")
        with patch(
            "pyicloud.services.photos.adoption._download_source",
            return_value=None if chunks is None else (chunk for chunk in chunks),
        ):
            status = adopt_photo_mirror(service, options)[0].status
        assert status == (
            "verified" if chunks == [b"a:", b"original"] else "content-mismatch"
        )


def test_local_change_during_verification() -> None:
    """Reject local changes while obtaining the remote content."""
    with _review_temp() as folder:
        asset = DummyAsset("a", "photo.jpg")
        service, options, _ = _mirror(folder, [asset])
        target = folder / "photo.jpg"
        target.write_bytes(b"a:original")

        def download(*_args: Any) -> bytes:
            target.write_bytes(b"x:original")
            return b"a:original"

        with patch(
            "pyicloud.services.photos.adoption._download_source", side_effect=download
        ):
            assert (
                adopt_photo_mirror(service, options, apply=True)[0].status
                == "protected"
            )
        assert target.read_bytes() == b"x:original"


def test_cross_manifest_claim_is_protected() -> None:
    """One local path cannot be claimed by two distinct library inventories."""
    with _review_temp() as folder:
        asset = DummyAsset("a", "photo.jpg")
        first, options, _ = _mirror(folder, [asset])
        target = folder / "photo.jpg"
        target.write_bytes(b"a:original")
        assert adopt_photo_mirror(first, options, apply=True)[0].status == "adopted"
        second, other, _ = _mirror(folder, [asset], shared=False)
        assert adopt_photo_mirror(second, other, apply=True)[0].status == "protected"
        assert target.read_bytes() == b"a:original"


def test_changed_remote_resource() -> None:
    """A refreshed resource is not attributed to the old revision."""
    with _review_temp() as folder:
        asset = DummyAsset("a", "photo.jpg")
        service, options, _ = _mirror(folder, [asset])
        (folder / "photo.jpg").write_bytes(b"a:original")

        def download(*_args: Any) -> bytes:
            asset.resources["original"].checksum = "changed"
            return b"a:original"

        with patch(
            "pyicloud.services.photos.adoption._download_source", side_effect=download
        ):
            assert adopt_photo_mirror(service, options)[0].status == "content-mismatch"


def test_change_before_claim() -> None:
    """Recheck the file immediately before recording the claim."""
    with _review_temp() as folder:
        asset = DummyAsset("a", "photo.jpg")
        service, options, _ = _mirror(folder, [asset])
        target = folder / "photo.jpg"
        target.write_bytes(b"a:original")

        def cursor() -> str:
            if library.sync_cursor.call_count == 2:
                target.write_bytes(b"x:original")
            return "stable"

        library = service.libraries[options.library]
        library.sync_cursor.side_effect = cursor
        assert adopt_photo_mirror(service, options, apply=True)[0].status == "protected"
        assert target.read_bytes() == b"x:original"


def test_adopted_files_remain_protected_from_recovery() -> None:
    """Even confirmed removal cannot grant recovery authority over adopted media."""
    with _review_temp() as folder:
        asset = DummyAsset("a", "photo.jpg")
        service, options, library = _mirror(folder, [asset])
        target = folder / "photo.jpg"
        target.write_bytes(b"a:original")
        assert adopt_photo_mirror(service, options, apply=True)[0].status == "adopted"
        with pytest.raises(PhotosServiceException, match="completed sync"):
            shared_cleanup(service, options, move=True)
        run_photo_sync(service, options)
        library.all = Inventory("Library", [])
        with patch(
            "pyicloud.services.photos.recovery.removal_evidence",
            return_value={"a": "revision"},
        ):
            for _ in range(2):
                assert (
                    shared_cleanup(service, options, move=True)[0].status == "protected"
                )
        assert target.read_bytes() == b"a:original"


def test_file_disappears_during_download() -> None:
    """A vanished file cannot be claimed even after successful transfer."""
    with _review_temp() as folder:
        asset = DummyAsset("a", "photo.jpg")
        service, options, _ = _mirror(folder, [asset])
        target = folder / "photo.jpg"
        target.write_bytes(b"a:original")

        def download(*_args: Any) -> bytes:
            target.unlink()
            return b"a:original"

        with patch(
            "pyicloud.services.photos.adoption._download_source", side_effect=download
        ):
            assert adopt_photo_mirror(service, options)[0].status == "protected"
