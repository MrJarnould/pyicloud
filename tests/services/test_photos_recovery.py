"""Reversible local cleanup for Shared Library mirrors."""

from __future__ import annotations

from dataclasses import replace
import os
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


@pytest.fixture(autouse=True)
def fixture_removals(monkeypatch: pytest.MonkeyPatch) -> None:
    """Supply revisions from the synthetic Shared Library."""

    def evidence(library: Any, missing: set[str], _active: set[str]) -> dict[str, str]:
        return {
            name: "revision" for name in missing if library.confirms_asset_removed(name)
        }

    monkeypatch.setattr("pyicloud.services.photos.recovery.removal_evidence", evidence)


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
        zone_id={"zoneName": "SharedSync-test", "ownerRecordName": "owner"},
        database_scope="shared",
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
        first = shared_cleanup(service, options, move=True)
        assert [item.status for item in first] == ["awaiting-second-scan"] * 2
        assert not inspect_recovery(folder)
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
        assert (
            shared_cleanup(service, options, move=True)[0].status
            == "awaiting-second-scan"
        )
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


@pytest.mark.parametrize("change", ["owner", "type", "database", "legacy"])
def test_shared_claim_requires_original_zone(change: str) -> None:
    """Even matching local bytes and account cannot authorize another zone."""
    with _review_temp() as folder:
        service, options, library = mirror(folder)
        if change == "owner":
            library.zone_id["ownerRecordName"] = "other"
        elif change == "type":
            library.zone_id["zoneType"] = "other"
        elif change == "database":
            library.database_scope = "private"
        else:
            with SQLitePhotoSyncState(
                folder / ".pyicloud-state" / "paths.sqlite3"
            ) as registry:
                registry.conn.execute("UPDATE synced_resources SET checksum = 'legacy'")
                registry.conn.commit()
        assert shared_cleanup(service, options, move=True)[0].status == "protected"
        assert (folder / "photo.jpg").is_file()
        assert not inspect_recovery(folder)


def test_refuse_unknown_shared_owner() -> None:
    """An incomplete shared zone or a changed binding cannot authorize moves."""
    with _review_temp() as folder:
        service, options, library = mirror(folder)
        library.zone_id.pop("ownerRecordName")
        with pytest.raises(PhotosServiceException, match="indexed"):
            shared_cleanup(service, options, move=True)
        library.zone_id["ownerRecordName"] = "owner"

        def changed(_: str) -> bool:
            library.zone_id["ownerRecordName"] = "other"
            return True

        library.confirms_asset_removed.side_effect = changed
        with pytest.raises(PhotosServiceException, match="identity"):
            shared_cleanup(service, options, move=True)
        assert (folder / "photo.jpg").is_file()


def test_recovery_requires_consecutive_complete_scans() -> None:
    """An incomplete run or changed library token cancels a prior observation."""
    with _review_temp() as folder:
        service, options, library = mirror(folder)
        assert (
            shared_cleanup(service, options, move=True)[0].status
            == "awaiting-second-scan"
        )
        library.all.count = 1
        with pytest.raises(PhotosServiceException, match="Incomplete"):
            shared_cleanup(service, options, move=True)
        library.all.count = 0
        assert (
            shared_cleanup(service, options, move=True)[0].status
            == "awaiting-second-scan"
        )
        library.sync_cursor.side_effect = ["start", "start", "changed"]
        with pytest.raises(PhotosServiceException, match="changed"):
            shared_cleanup(service, options, move=True)
        assert (folder / "photo.jpg").is_file()
        assert not inspect_recovery(folder)


@pytest.mark.parametrize("change", ["still", "motion", "missing", "sidecar", "linked"])
def test_recovery_protects_asset_group(change: str) -> None:
    """A protected member prevents all moves for the same asset."""
    with _review_temp() as folder:
        service, options, _ = mirror(folder, live=True)
        still, motion = folder / "live.jpg", folder / "live.mov"
        if change == "still":
            still.write_bytes(b"edited")
        elif change == "motion":
            motion.write_bytes(b"edited")
        elif change == "missing":
            motion.unlink()
        elif change == "sidecar":
            (folder / "live.jpg.xmp").write_bytes(b"edited metadata")
        else:
            os.link(motion, folder / "user.mov")
        for move in (False, True, True):
            assert [i.status for i in shared_cleanup(service, options, move=move)] == [
                "protected",
                "protected",
            ]
        assert still.exists()
        assert motion.exists() == (change != "missing")
        assert not inspect_recovery(folder)
        with SQLitePhotoSyncState(options.state_path()) as state:
            assert state.resource_count() == 2


def test_recovery_rolls_back_group_before_commit() -> None:
    """Restoring the first moved file after failure permits a later retry."""
    with _review_temp() as folder:
        service, options, _ = mirror(folder, live=True)
        assert {i.status for i in shared_cleanup(service, options, move=True)} == {
            "awaiting-second-scan"
        }
        original = os.replace

        def fail_second(source: Path, target: Path) -> None:
            if source.name == "live.mov":
                raise OSError("locked")
            original(source, target)

        with patch.object(os, "replace", side_effect=fail_second):
            assert {i.status for i in shared_cleanup(service, options, move=True)} == {
                "move-failed"
            }
        assert (folder / "live.jpg").read_bytes() == b"live:original"
        assert (folder / "live.mov").read_bytes() == b"live:original_video"
        assert not inspect_recovery(folder)
        assert {i.status for i in shared_cleanup(service, options, move=True)} == {
            "moved"
        }
        assert len(inspect_recovery(folder)) == 2
