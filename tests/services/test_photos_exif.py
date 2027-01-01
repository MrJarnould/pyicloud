"""Regression tests for loss-preserving JPEG EXIF timestamp updates."""

from datetime import datetime, timedelta, timezone
from pathlib import Path
import struct
from typing import Any, cast
from unittest.mock import MagicMock

import pytest

from pyicloud.services.photos._exif import (
    _companion_update,
    _extract_exif_payload,
    update_exif_datetime,
)
from pyicloud.services.photos.materialize import set_exif_datetime_if_missing
from tests.services.test_photos_sync import MINIMAL_JPEG

TAKEN = datetime(
    2026, 12, 31, 23, 59, 58, 123456, timezone(timedelta(hours=5, minutes=30))
)
ORIGINAL = b"2024:07:08 13:14:15\x00"
EXIF = b"Exif\x00\x00"
MAKER = b"opaque maker data"
THUMB = b"thumbnail bytes"
Entry = tuple[int, int, int]


def _marker(code: int, data: bytes) -> bytes:
    return bytes((0xFF, code)) + struct.pack(">H", len(data) + 2) + data


def _jpeg(tiff: bytes) -> bytes:
    # Preserve the non-EXIF APP1 and real JPEG scan bytes exactly.
    return MINIMAL_JPEG[:2] + _marker(0xE1, EXIF + tiff) + MINIMAL_JPEG[2:]


def _directory(entries: dict[int, Entry], order: str, following: int = 0) -> bytes:
    return (
        struct.pack(f"{order}H", len(entries))
        + b"".join(
            struct.pack(f"{order}HHII", tag, *entry)
            for tag, entry in sorted(entries.items())
        )
        + struct.pack(f"{order}I", following)
    )


def _read_directory(
    data: bytes, offset: int, order: str
) -> tuple[dict[int, Entry], int]:
    """Independently decode directory entries for byte-level assertions."""
    count = struct.unpack_from(f"{order}H", data, offset)[0]
    entries = {}
    for index in range(count):
        tag, kind, size, value = struct.unpack_from(
            f"{order}HHII", data, offset + 2 + 12 * index
        )
        entries[tag] = (kind, size, value)
    following = struct.unpack_from(f"{order}I", data, offset + 2 + 12 * count)[0]
    return entries, following


def _text(data: bytes, entry: Entry) -> bytes:
    kind, count, value = entry
    assert kind == 2
    if count <= 4:
        raw = value.to_bytes(4, "big" if data[:2] == b"MM" else "little")[:count]
    else:
        raw = data[value : value + count]
    return raw.rstrip(b"\x00")


def _synthetic_tiff(
    order: str, *, timestamp: bytes = ORIGINAL, companion: bytes | None = None
) -> bytes:
    """Build a TIFF with existing camera, GPS, Exif and thumbnail metadata."""
    data = bytearray(b"II*\x00" if order == "<" else b"MM\x00*")
    data.extend(b"\x00" * 4)

    def append(blob: bytes) -> int:
        offset = len(data)
        data.extend(blob)
        return offset

    original = append(timestamp)
    camera = append(b"Existing camera\x00")
    maker = append(MAKER)
    thumb = append(THUMB)
    companion_entry = (2, len(companion), append(companion)) if companion else None
    gps = append(
        _directory(
            {
                0: (
                    1,
                    4,
                    int.from_bytes(
                        b"\x02\x03\x00\x00", "little" if order == "<" else "big"
                    ),
                )
            },
            order,
        )
    )
    thumbnail = append(
        _directory({0x0201: (4, 1, thumb), 0x0202: (4, 1, len(THUMB))}, order)
    )
    exif_entries = {
        0x9003: (2, len(timestamp), original),
        0x927C: (7, len(MAKER), maker),
    }
    if companion_entry is not None:
        exif_entries[0x9010] = companion_entry
    exif = append(_directory(exif_entries, order))
    orientation = int.from_bytes(
        struct.pack(f"{order}H", 6) + b"\x00\x00", "little" if order == "<" else "big"
    )
    root = append(
        _directory(
            {
                0x010F: (2, len(b"Existing camera\x00"), camera),
                0x0112: (3, 1, orientation),
                0x8769: (4, 1, exif),
                0x8825: (4, 1, gps),
            },
            order,
            thumbnail,
        )
    )
    struct.pack_into(f"{order}I", data, 4, root)
    return bytes(data)


@pytest.mark.parametrize("order", ["<", ">"])
def test_fill_dates_without_relocating_existing_metadata(order: str) -> None:
    """Keep existing date, orientation, manufacturer, GPS and thumbnail bytes."""
    source = _synthetic_tiff(order)
    xmp = _marker(0xE1, b"http://ns.adobe.com/xap/1.0/\x00<metadata/>")
    jpeg = MINIMAL_JPEG[:2] + xmp + _marker(0xE1, EXIF + source) + MINIMAL_JPEG[2:]
    updated = update_exif_datetime(jpeg_bytes=jpeg, taken_at=TAKEN)
    tiff = _extract_exif_payload(updated)
    assert tiff is not None
    assert tiff[:4] == source[:4] and tiff[8 : len(source)] == source[8:]
    assert (
        updated
        == MINIMAL_JPEG[:2] + xmp + _marker(0xE1, EXIF + tiff) + MINIMAL_JPEG[2:]
    )
    root, thumb = _read_directory(
        tiff, struct.unpack_from(f"{order}I", tiff, 4)[0], order
    )
    old_root, old_thumb = _read_directory(
        source, struct.unpack_from(f"{order}I", source, 4)[0], order
    )
    exif, _ = _read_directory(tiff, root[0x8769][2], order)
    old_exif, _ = _read_directory(source, old_root[0x8769][2], order)
    assert thumb == old_thumb and all(
        root[tag] == old_root[tag] for tag in (0x010F, 0x0112, 0x8825)
    )
    assert exif[0x927C] == old_exif[0x927C]
    assert _text(tiff, exif[0x9003]) == ORIGINAL.rstrip(b"\x00")
    assert (
        _text(tiff, root[0x0132]) == _text(tiff, exif[0x9004]) == b"2026:12:31 23:59:58"
    )
    assert _text(tiff, exif[0x9010]) == _text(tiff, exif[0x9012]) == b"+05:30"
    assert _text(tiff, exif[0x9290]) == _text(tiff, exif[0x9292]) == b"123456"
    assert 0x9011 not in exif and 0x9291 not in exif
    assert update_exif_datetime(jpeg_bytes=updated, taken_at=None) == updated


@pytest.mark.parametrize(
    "offset, expected",
    [
        (timezone(timedelta(hours=-3, minutes=-30)), b"-03:30"),
        (timezone.utc, b"+00:00"),
        (timezone(timedelta(seconds=30)), None),
        (None, None),
    ],
)
def test_new_exif_dates_and_timezone(offset: Any, expected: bytes | None) -> None:
    """New EXIF preserves wall-clock time, with an offset only if representable."""
    taken = datetime(1, 1, 2, 3, 4, 5, tzinfo=offset)
    updated = update_exif_datetime(jpeg_bytes=MINIMAL_JPEG, taken_at=taken)
    tiff = _extract_exif_payload(updated)
    assert tiff is not None
    root, _ = _read_directory(tiff, struct.unpack_from("<I", tiff, 4)[0], "<")
    exif, _ = _read_directory(tiff, root[0x8769][2], "<")
    assert all(
        _text(tiff, entry) == b"0001:01:02 03:04:05"
        for entry in (root[0x0132], exif[0x9003], exif[0x9004])
    )
    for tag in (0x9010, 0x9011, 0x9012):
        if expected is None:
            assert tag not in exif
        else:
            assert _text(tiff, exif[tag]) == expected
    # Keep leading JFIF in place when inserting the new EXIF marker.
    assert updated[:4] == MINIMAL_JPEG[:4]
    assert update_exif_datetime(jpeg_bytes=updated, taken_at=TAKEN) == updated


def test_blank_date_and_matching_companion() -> None:
    """Repair an explicit empty date while keeping a pre-existing compatible offset."""
    source = _synthetic_tiff(
        "<", timestamp=b"0000:00:00 00:00:00\x00", companion=b"+05:30\x00"
    )
    updated = update_exif_datetime(jpeg_bytes=_jpeg(source), taken_at=TAKEN)
    tiff = _extract_exif_payload(updated)
    assert tiff is not None
    root, _ = _read_directory(tiff, struct.unpack_from("<I", tiff, 4)[0], "<")
    exif, _ = _read_directory(tiff, root[0x8769][2], "<")
    assert _text(tiff, exif[0x9003]) == b"2026:12:31 23:59:58"
    assert _text(tiff, exif[0x9011]) == b"+05:30"


@pytest.mark.parametrize(
    "timestamp", [b"not a date\x00", b"2026:02:30 00:00:00\x00", b"\xff" * 19 + b"\x00"]
)
def test_invalid_existing_dates_are_not_replaced(timestamp: bytes) -> None:
    """Refuse malformed nonempty timestamp values without replacing them."""
    with pytest.raises(OSError, match="Invalid EXIF date"):
        update_exif_datetime(
            jpeg_bytes=_jpeg(_synthetic_tiff("<", timestamp=timestamp)), taken_at=TAKEN
        )


def test_refuse_conflicting_companion() -> None:
    """Do not attach a new timestamp to a contradictory existing offset."""
    with pytest.raises(OSError, match="Conflicting EXIF"):
        update_exif_datetime(
            jpeg_bytes=_jpeg(_synthetic_tiff("<", companion=b"-05:00\x00")),
            taken_at=TAKEN,
        )


def test_refuse_full_segment() -> None:
    """Reject an EXIF segment that cannot grow within the JPEG size limit."""
    source = _synthetic_tiff("<").ljust(65527, b"\x00")
    with pytest.raises(OSError, match="no room"):
        update_exif_datetime(jpeg_bytes=_jpeg(source), taken_at=TAKEN)


def test_refuse_duplicate_exif_or_multi_picture() -> None:
    """Reject ambiguous EXIF and unsafe JPEG segment layouts."""
    segment = _marker(0xE1, EXIF + _synthetic_tiff("<"))
    for jpeg, match in (
        (b"\xff\xd8" + segment * 2 + b"\xff\xd9", "Multiple EXIF"),
        (
            b"\xff\xd8" + segment + _marker(0xE2, b"MPF\x00data") + b"\xff\xd9",
            "multi-picture",
        ),
        (b"\xff\xd8" + segment + b"\x00\x00", "Unable to parse"),
        (b"\xff\xd8\xff\xd0\xff\xd9", "Unable to parse"),
    ):
        with pytest.raises(OSError, match=match):
            update_exif_datetime(jpeg_bytes=jpeg, taken_at=TAKEN)


def test_jpeg_fill_bytes_and_temporary_marker_are_preserved() -> None:
    """Allow valid JPEG fill bytes and standalone temporary markers."""
    jpeg = b"\xff\xd8\xff\x01\xff\xff\xd9"
    updated = update_exif_datetime(jpeg_bytes=jpeg, taken_at=TAKEN)
    assert updated.endswith(jpeg[2:])


@pytest.mark.parametrize(
    "kind", ["type", "offset", "pointer", "cycle", "overlap", "duplicate", "magic"]
)
def test_refuse_malformed_tiff_without_writing(kind: str) -> None:
    """Corrupt directory structure and invalid date pointers are not patched."""
    tiff = bytearray(_synthetic_tiff("<"))
    root_offset = struct.unpack_from("<I", tiff, 4)[0]
    root, _ = _read_directory(bytes(tiff), root_offset, "<")
    exif_offset = root[0x8769][2]
    # The Exif IFD begins with DateTimeOriginal, then MakerNote.
    entry = exif_offset + 2
    if kind == "type":
        struct.pack_into("<H", tiff, entry + 2, 4)
    elif kind == "offset":
        struct.pack_into("<I", tiff, entry + 8, len(tiff) + 1)
    elif kind == "pointer":
        struct.pack_into("<H", tiff, root_offset + 2 + 2 * 12 + 2, 2)
    elif kind == "cycle":
        struct.pack_into("<I", tiff, root_offset + 2 + 12 * len(root), root_offset)
    elif kind == "overlap":
        struct.pack_into("<I", tiff, root_offset + 2 + 2 * 12 + 8, root_offset)
    elif kind == "duplicate":
        struct.pack_into("<H", tiff, entry + 12, 0x9003)
    else:
        struct.pack_into("<H", tiff, 2, 43)
    path = MagicMock()
    path.suffix = ".jpg"
    path.read_bytes.return_value = _jpeg(bytes(tiff))
    set_exif_datetime_if_missing(cast(Path, path), TAKEN)
    with pytest.raises(OSError):
        set_exif_datetime_if_missing(cast(Path, path), TAKEN, strict=True)
    path.write_bytes.assert_not_called()


def test_exif_missing_capture_date_and_short_write() -> None:
    """Fail before publication on a missing required date or incomplete write."""
    path = MagicMock()
    path.suffix = ".jpeg"
    path.read_bytes.return_value = MINIMAL_JPEG
    with pytest.raises(OSError, match="Missing capture date"):
        set_exif_datetime_if_missing(cast(Path, path), None, strict=True)
    path.write_bytes.assert_not_called()
    path.write_bytes.return_value = 10
    with pytest.raises(OSError, match="Incomplete EXIF write"):
        set_exif_datetime_if_missing(cast(Path, path), TAKEN, strict=True)


@pytest.mark.parametrize(
    "existing, expected", [("123", True), ("124", False), ("0", False)]
)
def test_compatible_existing_fractional_seconds(existing: str, expected: bool) -> None:
    """Compare decimal fractional seconds rather than their literal spelling."""
    # Date companion values use decimal fractional seconds, not string equality.
    entry = (
        2,
        len(existing) + 1,
        int.from_bytes(existing.encode().ljust(4, b"\x00"), "little"),
    )
    if expected:
        assert _companion_update(b"II", {0x9290: entry}, 0x9290, "123000") is None
    else:
        with pytest.raises(OSError, match="Conflicting"):
            _companion_update(b"II", {0x9290: entry}, 0x9290, "123000")
