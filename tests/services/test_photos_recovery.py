"""Reversible local cleanup for Shared Library mirrors."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock, patch

import pytest

from pyicloud.services.photos import (
    PhotosServiceException,
    PhotoSyncOptions,
    run_photo_sync,
)
from pyicloud.services.photos.recovery import (
    inspect_recovery,
    restore_photo,
    shared_cleanup,
)
from pyicloud.services.photos.state import SQLitePhotoSyncState
from tests.services.test_photos_sync import (
    DummyAlbum,
    DummyAsset,
    _live_sync_asset,
    _review_temp,
)


class Inventory(DummyAlbum):
    """Expose the reported count independently from enumeration."""

    count = 0

    def __len__(self) -> int:
        return self.count


def mirror(folder: Path, *, live: bool = False) -> tuple[Any, PhotoSyncOptions, Any]:
    """Start with a genuine synced file and a subsequent empty inventory."""
    options = PhotoSyncOptions(folder, library="shared:SharedSync-test")
    album = Inventory(
        "Library", [_live_sync_asset() if live else DummyAsset("a", "photo.jpg")]
    )
    album.count = 1
    library = SimpleNamespace(
        scope="shared-library",
        zone_id={"zoneName": "SharedSync-test"},
        indexing_state="FINISHED",
        all=album,
        sync_cursor=Mock(return_value="stable"),
        confirms_asset_removed=Mock(return_value=True),
    )
    service = SimpleNamespace(
        params={"dsid": "account"}, libraries={options.library: library}
    )
    result = run_photo_sync(service, options)
    assert result.downloaded_count == (2 if live else 1)
    library.all = Inventory("Library", [])
    return service, options, library


def test_report_move_inspect_restore() -> None:
    """Preview is read-only and restore never replaces an occupied path."""
    with _review_temp() as folder:
        service, options, library = mirror(folder, live=True)
        sidecar = folder / "live.jpg.xmp"
        sidecar.write_bytes(b"edited")
        before = {
            path: path.read_bytes() for path in folder.rglob("*") if path.is_file()
        }
        report = shared_cleanup(service, options)
        assert [item.status for item in report] == ["candidate", "candidate"]
        assert before == {
            path: path.read_bytes() for path in folder.rglob("*") if path.is_file()
        }
        assert not inspect_recovery(folder)
        library.confirms_asset_removed.assert_called_once_with("live")
        moved = shared_cleanup(service, options, move=True)
        assert len(moved) == 2
        assert not shared_cleanup(service, options)
        assert {item.status for item in inspect_recovery(folder)} == {"available"}
        for item in moved:
            target = folder / item.path
            assert not target.exists()
            target.write_bytes(b"user")
            with pytest.raises(FileExistsError):
                restore_photo(folder, item.recovery_id)
            assert target.read_bytes() == b"user"
            target.unlink()
            assert restore_photo(folder, item.recovery_id).status == "restored"
            assert target.read_bytes() == before[target]
        assert not inspect_recovery(folder)
        assert sidecar.read_bytes() == b"edited"


def test_missing_is_not_proof() -> None:
    """A missing page or a negative lookup never authorizes cleanup."""
    with _review_temp() as folder:
        service, options, library = mirror(folder)
        library.confirms_asset_removed.return_value = False
        assert shared_cleanup(service, options, move=True)[0].status == "unconfirmed"
        library.all.count = 1
        with pytest.raises(PhotosServiceException, match="Incomplete"):
            shared_cleanup(service, options, move=True)
        library.all = Inventory("Library", [DummyAsset("a", "photo.jpg")])
        library.all.count = 1
        assert not shared_cleanup(service, options, move=True)
        assert (folder / "photo.jpg").is_file()


def test_refuse_unstable_inventory() -> None:
    """Abort before moving any file on changes between observations."""
    with _review_temp() as folder:
        service, options, library = mirror(folder)
        with (
            patch(
                "pyicloud.services.photos.recovery._inventory",
                side_effect=[set(), {"a"}],
            ),
            pytest.raises(PhotosServiceException, match="disagree"),
        ):
            shared_cleanup(service, options, move=True)
        library.sync_cursor.side_effect = ["first", "second"]
        with pytest.raises(PhotosServiceException, match="changed"):
            shared_cleanup(service, options, move=True)
        assert (folder / "photo.jpg").exists()


def test_refuse_ineligible_mirrors() -> None:
    """Unbound, incomplete and filtered mirrors lack authority to move files."""
    with _review_temp() as folder:
        service, options, library = mirror(folder)
        for invalid in [
            replace(options, albums=("Favorites",)),
            replace(options, directory=folder / "other"),
        ]:
            with pytest.raises(PhotosServiceException):
                shared_cleanup(service, invalid, move=True)
        library.scope = "private"
        with pytest.raises(PhotosServiceException, match="indexed"):
            shared_cleanup(service, options, move=True)
        library.scope = "shared-library"
        with (
            patch.dict(service.params, dsid="other"),
            pytest.raises(PhotosServiceException, match="completed"),
        ):
            shared_cleanup(service, options, move=True)
        with SQLitePhotoSyncState(options.state_path()) as state:
            state.set_sync_cursor(None)
        with pytest.raises(PhotosServiceException, match="completed"):
            shared_cleanup(service, options, move=True)
        assert (folder / "photo.jpg").exists()


def test_modified_file_protected() -> None:
    """Changed bytes are outside the sync engine's ownership."""
    with _review_temp() as folder:
        service, options, _ = mirror(folder)
        target = folder / "photo.jpg"
        target.write_bytes(b"local")
        assert shared_cleanup(service, options, move=True)[0].status == "protected"
        assert target.read_bytes() == b"local"


def test_untrusted_recovery_state() -> None:
    """Reject damaged media, malformed receipts and redirected paths."""
    with _review_temp() as folder:
        service, options, _ = mirror(folder)
        token = shared_cleanup(service, options, move=True)[0].recovery_id
        root = folder / ".pyicloud-state" / "recovery"
        slot = root / token
        (slot / "media").write_bytes(b"bad")
        assert inspect_recovery(folder)[0].status == "unverified"
        with pytest.raises(PhotosServiceException, match="verify"):
            restore_photo(folder, token)
        receipt = slot / "receipt.json"
        receipt.write_text('{"path":"../escape"}', encoding="utf-8")
        assert inspect_recovery(folder)[0].status == "unverified"
        receipt.unlink()
        with pytest.raises(PhotosServiceException, match="receipt"):
            restore_photo(folder, token)
        with pytest.raises(PhotosServiceException, match="ID"):
            restore_photo(folder, "../test")
        root.rename(root.with_name("old"))
        root.symlink_to(root.with_name("old"))
        with pytest.raises(PhotosServiceException, match="redirected"):
            inspect_recovery(folder)
