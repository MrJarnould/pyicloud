"""Loss-preserving JPEG EXIF timestamp materialization."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime
import struct
from typing import cast

_EXIF_PREFIX = b"Exif\x00\x00"
_EXIF_POINTER = 0x8769
_INVALID_JPEG = "Unable to parse JPEG markers"
ExifIfd = dict[int, tuple[int, int, int]]


@dataclass(slots=True)
class _Directory:
    offset: int
    entries: ExifIfd
    next_offset: int

    @property
    def end(self) -> int:
        """Return the first byte after the directory table and next pointer."""
        return self.offset + 2 + 12 * len(self.entries) + 4


@dataclass(slots=True)
class _JpegHeader:
    exif: tuple[int, int] | None = None
    insertion: int = 2
    multi_picture: bool = False


def _marker_at(jpeg: bytes, index: int) -> tuple[int, int]:
    # A marker may have FF fill bytes ahead of its marker code.
    while jpeg[index : index + 2] == b"\xff\xff":
        index += 1
    if index + 2 > len(jpeg) or jpeg[index] != 0xFF:
        raise OSError(_INVALID_JPEG)
    return index, jpeg[index + 1]


def _header_markers(jpeg: bytes) -> Iterator[tuple[int, int, int, int]]:
    if len(jpeg) < 4 or jpeg[:2] != b"\xff\xd8":
        raise OSError(_INVALID_JPEG)
    index = 2
    while True:
        index, marker = _marker_at(jpeg, index)
        if marker == 0xD9:
            return
        if marker in {0x00, 0xD8} or 0xD0 <= marker <= 0xD7:
            raise OSError(_INVALID_JPEG)
        if marker == 0x01:
            index += 2
            continue
        bounds = _jpeg_segment_bounds(jpeg, index)
        if bounds is None:
            raise OSError(_INVALID_JPEG)
        if marker == 0xDA:
            return
        start, end = bounds
        yield marker, index, start, end
        index = end


def _jpeg_header(jpeg: bytes) -> _JpegHeader:
    """Locate a single EXIF segment without reading compressed scan data."""
    header = _JpegHeader()
    for marker, index, start, end in _header_markers(jpeg):
        if marker == 0xE0 and index == header.insertion:
            # Keep a leading JFIF/JFXX segment immediately after SOI.
            header.insertion = end
        if marker == 0xE1 and jpeg[start:end].startswith(_EXIF_PREFIX):
            if header.exif is not None:
                raise OSError("Multiple EXIF segments cannot be safely edited")
            header.exif = (index, end)
        if marker == 0xE2 and jpeg[start:end].startswith(b"MPF\x00"):
            header.multi_picture = True
    return header


def _jpeg_segment_bounds(jpeg: bytes, index: int) -> tuple[int, int] | None:
    if index + 4 > len(jpeg):
        return None
    segment_length = struct.unpack(">H", jpeg[index + 2 : index + 4])[0]
    if segment_length < 2 or index + 2 + segment_length > len(jpeg):
        return None
    return index + 4, index + 2 + segment_length


def _extract_exif_payload(jpeg_bytes: bytes) -> bytes | None:
    try:
        segment = _jpeg_header(jpeg_bytes).exif
    except OSError:
        return None
    if segment is None:
        return None
    start, end = segment
    return jpeg_bytes[start + 4 + len(_EXIF_PREFIX) : end]


def _tiff_byte_order(exif_payload: bytes) -> bytes | None:
    if exif_payload[:2] == b"II":
        return b"<"
    if exif_payload[:2] == b"MM":
        return b">"
    return None


def _read_directory(tiff: bytes, offset: int, fmt: bytes) -> _Directory:
    parsed = _parse_tiff_ifd(tiff, offset)
    count = _read_uint16(tiff, offset, fmt)
    if offset < 8 or parsed is None or count is None or count != len(parsed[1]):
        raise OSError("Unable to parse EXIF directory")
    next_offset = _read_uint32(tiff, offset + 2 + 12 * count, fmt)
    if next_offset is None:
        raise OSError("Unable to parse EXIF directory")
    return _Directory(offset, parsed[1], next_offset)


def _load_directories(tiff: bytes) -> tuple[bytes, _Directory, _Directory]:
    fmt = _tiff_byte_order(tiff)
    if fmt is None or _read_uint16(tiff, 2, fmt) != 42:
        raise OSError("Unable to parse EXIF header")
    root_offset = _read_uint32(tiff, 4, fmt)
    if root_offset is None:
        raise OSError("Unable to parse EXIF header")
    root = _read_directory(tiff, root_offset, fmt)
    exif = _Directory(0, {}, 0)
    if _EXIF_POINTER in root.entries:
        offset = _read_long_tag(tiff, root.entries, _EXIF_POINTER)
        if offset is None:
            raise OSError("Unable to parse EXIF pointer")
        exif = _read_directory(tiff, offset, fmt)
        if root.offset < exif.end and exif.offset < root.end:
            raise OSError("Overlapping EXIF directories")
    for directory in (root, exif):
        if directory.next_offset:
            following = _read_directory(tiff, directory.next_offset, fmt)
            if any(
                other.offset
                and other.offset < following.end
                and following.offset < other.end
                for other in (root, exif)
            ):
                raise OSError("Overlapping EXIF directories")
    return fmt, root, exif


def _strict_ascii(tiff: bytes, entries: ExifIfd, tag: int) -> str:
    """Read an existing date-related field, rejecting corrupt storage."""
    if tag not in entries:
        return ""
    field_type, count, value = entries[tag]
    if field_type != 2 or count < 1:
        raise OSError("Invalid EXIF date field type")
    if count <= 4:
        raw = struct.pack(">I" if tiff[:2] == b"MM" else "<I", value)[:count]
    elif value >= 8 and value + count <= len(tiff):
        raw = tiff[value : value + count]
    else:
        raise OSError("Invalid EXIF date field offset")
    try:
        return raw.rstrip(b"\x00").decode("ascii").strip()
    except UnicodeDecodeError as exc:
        raise OSError("Invalid EXIF date field text") from exc


def _has_date(tiff: bytes, entries: ExifIfd, tag: int) -> bool:
    value = _strict_ascii(tiff, entries, tag)
    # Empty EXIF dates may contain only whitespace and date separators or zeros.
    if not value or not value.strip("0: "):
        return False
    try:
        if len(value) != 19:
            raise ValueError("Invalid date length")
        datetime.strptime(value, "%Y:%m:%d %H:%M:%S")
    except ValueError as exc:
        raise OSError("Invalid EXIF date value") from exc
    return True


def _jpeg_has_exif_datetime(jpeg_bytes: bytes) -> bool:
    """Report a readable date in any of the three EXIF timestamp fields."""
    tiff = _extract_exif_payload(jpeg_bytes)
    if tiff is None:
        return False
    try:
        _, root, exif = _load_directories(tiff)
        return any(
            _has_date(tiff, directory.entries, tag)
            for directory, tag in ((root, 0x0132), (exif, 0x9003), (exif, 0x9004))
        )
    except OSError:
        return False


def _time_offset(taken_at: datetime) -> str | None:
    offset = taken_at.utcoffset()
    if offset is None or offset.total_seconds() % 60:
        # EXIF offsets represent whole minutes; never round an actual offset.
        return None
    minutes = int(offset.total_seconds() // 60)
    hours, remainder = divmod(abs(minutes), 60)
    return f"{'-' if minutes < 0 else '+'}{hours:02d}:{remainder:02d}"


def _companion_update(
    tiff: bytes, entries: ExifIfd, tag: int, desired: str | None
) -> str | None:
    existing = _strict_ascii(tiff, entries, tag)
    if existing:
        compatible = existing == desired
        if tag in {0x9290, 0x9291, 0x9292} and existing.isdigit():
            compatible = existing.rstrip("0") == (desired or "").rstrip("0")
        if not compatible:
            raise OSError("Conflicting EXIF date companion")
        return None
    return desired


def _append_ascii(tiff: bytearray, entries: ExifIfd, updates: dict[int, str]) -> None:
    for tag, text in updates.items():
        raw = text.encode("ascii") + b"\x00"
        # TIFF stores short ASCII values inline in the four-byte value slot.
        if len(raw) <= 4:
            value = int.from_bytes(
                raw.ljust(4, b"\x00"), "big" if tiff[:2] == b"MM" else "little"
            )
        else:
            value = _append_aligned(tiff, raw)
        entries[tag] = (2, len(raw), value)


def _append_aligned(tiff: bytearray, data: bytes) -> int:
    if len(tiff) % 2:
        tiff.append(0)
    offset = len(tiff)
    tiff.extend(data)
    return offset


def _append_directory(tiff: bytearray, directory: _Directory, fmt: bytes) -> int:
    # Preserve every existing entry, including inline bytes and opaque offsets.
    order = fmt.decode()
    data = (
        struct.pack(f"{order}H", len(directory.entries))
        + b"".join(
            struct.pack(f"{order}HHII", tag, *entry)
            for tag, entry in sorted(directory.entries.items())
        )
        + struct.pack(f"{order}I", directory.next_offset)
    )
    return _append_aligned(tiff, data)


def _date_updates(
    tiff: bytes, root: _Directory, exif: _Directory, taken_at: datetime | None
) -> tuple[dict[int, str], dict[int, str]]:
    root_updates: dict[int, str] = {}
    exif_updates: dict[int, str] = {}
    for directory, updates, tag, offset_tag, fraction_tag in (
        (root, root_updates, 0x0132, 0x9010, 0x9290),
        (exif, exif_updates, 0x9003, 0x9011, 0x9291),
        (exif, exif_updates, 0x9004, 0x9012, 0x9292),
    ):
        if _has_date(tiff, directory.entries, tag):
            continue
        if taken_at is None:
            raise OSError("Missing capture date for EXIF update")
        updates[tag] = f"{taken_at.year:04d}:" + taken_at.strftime("%m:%d %H:%M:%S")
        for companion, desired in (
            (offset_tag, _time_offset(taken_at)),
            (
                fraction_tag,
                f"{taken_at.microsecond:06d}" if taken_at.microsecond else None,
            ),
        ):
            value = _companion_update(tiff, exif.entries, companion, desired)
            if value is not None:
                exif_updates[companion] = value
    return root_updates, exif_updates


def _update_tiff_dates(tiff: bytes, taken_at: datetime | None) -> bytes:
    fmt, root, exif = _load_directories(tiff)
    root_updates, exif_updates = _date_updates(tiff, root, exif, taken_at)
    if not root_updates and not exif_updates:
        return tiff
    # Append new directory tables and values instead of relocating opaque data.
    # This leaves GPS, thumbnail, MakerNote and other existing offsets intact.
    updated = bytearray(tiff)
    _append_ascii(updated, exif.entries, exif_updates)
    if exif_updates:
        root.entries[_EXIF_POINTER] = (4, 1, _append_directory(updated, exif, fmt))
    _append_ascii(updated, root.entries, root_updates)
    # Only the TIFF header's first-directory pointer changes in the old bytes.
    struct.pack_into(
        f"{fmt.decode()}I", updated, 4, _append_directory(updated, root, fmt)
    )
    return bytes(updated)


def update_exif_datetime(*, jpeg_bytes: bytes, taken_at: datetime | None) -> bytes:
    """Return a JPEG with missing EXIF timestamps safely filled."""
    header = _jpeg_header(jpeg_bytes)
    if header.exif is None:
        start = end = header.insertion
        tiff = b"II*\x00\x08\x00\x00\x00" + b"\x00" * 6
    else:
        start, end = header.exif
        tiff = jpeg_bytes[start + 4 + len(_EXIF_PREFIX) : end]
    updated = _update_tiff_dates(tiff, taken_at)
    if updated == tiff:
        return jpeg_bytes
    if header.multi_picture:
        raise OSError("Cannot safely rewrite multi-picture JPEG offsets")
    payload = _EXIF_PREFIX + updated
    if len(payload) + 2 > 0xFFFF:
        raise OSError("EXIF segment has no room for date fields")
    return (
        jpeg_bytes[:start]
        + b"\xff\xe1"
        + struct.pack(">H", len(payload) + 2)
        + payload
        + jpeg_bytes[end:]
    )


def _parse_tiff_ifd(
    exif_payload: bytes, offset: int
) -> tuple[bytes, dict[int, tuple[int, int, int]]] | None:
    if len(exif_payload) < 8 or offset + 2 > len(exif_payload):
        return None
    byte_order = exif_payload[:2]
    if byte_order == b"II":
        fmt = b"<"
    elif byte_order == b"MM":
        fmt = b">"
    else:
        return None

    count = _read_uint16(exif_payload, offset, fmt)
    if count is None:
        return None
    entries: dict[int, tuple[int, int, int]] = {}
    entry_offset = offset + 2
    for _ in range(count):
        if entry_offset + 12 > len(exif_payload):
            return None
        tag = _read_uint16(exif_payload, entry_offset, fmt)
        field_type = _read_uint16(exif_payload, entry_offset + 2, fmt)
        item_count = _read_uint32(exif_payload, entry_offset + 4, fmt)
        value_offset = _read_uint32(exif_payload, entry_offset + 8, fmt)
        if (
            tag is None
            or field_type is None
            or item_count is None
            or value_offset is None
        ):
            return None
        entries[int(tag)] = (int(field_type), int(item_count), int(value_offset))
        entry_offset += 12
    return fmt, entries


def _read_ascii_tag(
    exif_payload: bytes, ifd: dict[int, tuple[int, int, int]], tag: int
) -> str | None:
    entry = ifd.get(tag)
    if entry is None:
        return None
    field_type, count, value_offset = entry
    if field_type != 2 or count < 1:
        return None
    if count <= 4:
        raw = struct.pack(">I" if exif_payload[:2] == b"MM" else "<I", value_offset)[
            :count
        ]
    elif value_offset + count <= len(exif_payload):
        raw = exif_payload[value_offset : value_offset + count]
    else:
        return None
    return raw.rstrip(b"\x00").decode("ascii", errors="ignore") or None


def _read_long_tag(
    _exif_payload: bytes, ifd: dict[int, tuple[int, int, int]], tag: int
) -> int | None:
    entry = ifd.get(tag)
    if entry is None:
        return None
    field_type, count, value_offset = entry
    if field_type != 4 or count != 1:
        return None
    return value_offset


def _read_uint16(data: bytes, offset: int, fmt: bytes) -> int | None:
    if offset + 2 > len(data):
        return None
    return cast(int, struct.unpack(f"{fmt.decode()}H", data[offset : offset + 2])[0])


def _read_uint32(data: bytes, offset: int, fmt: bytes) -> int | None:
    if offset + 4 > len(data):
        return None
    return cast(int, struct.unpack(f"{fmt.decode()}I", data[offset : offset + 4])[0])
