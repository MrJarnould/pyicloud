"""Local materialization helpers for the Photos sync engine."""

from __future__ import annotations

import base64
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import errno
import json
import logging
import os
from pathlib import Path
import plistlib
import re
import secrets
import stat
from typing import Any
from xml.etree import ElementTree
import zlib

from pyicloud.common.cloudkit.models import CKRecord, CKTimestampField

from ._exif import update_exif_datetime
from .mappers import decode_encrypted_text, record_field_value

LOGGER = logging.getLogger(__name__)
RAW_EXTENSIONS = frozenset({
    ".arw",
    ".cr2",
    ".cr3",
    ".crw",
    ".dng",
    ".nef",
    ".nrf",
    ".nrw",
    ".orf",
    ".pef",
    ".raf",
    ".rw2",
})
PYICLOUD_XMP_TOOLKIT = "pyicloud photos-cloudkit"
RDF_DESCRIPTION = "rdf:Description"
RDF_ABOUT = "rdf:about"
# Canonical IPTC XMP namespace URI (not a network endpoint).
IPTC_EXT_NS = "http://iptc.org/std/Iptc4xmpExt/2008-02-29/"  # noqa: S5332


@dataclass(slots=True)
class PhotoXmpMetadata:
    """Metadata exported into XMP sidecars."""

    toolkit: str
    title: str | None = None
    description: str | None = None
    orientation: int | None = None
    make: str | None = None
    digital_source_type: str | None = None
    keywords: list[str] | None = None
    gps_altitude: float | None = None
    gps_latitude: float | None = None
    gps_longitude: float | None = None
    gps_speed: float | None = None
    gps_timestamp: datetime | None = None
    create_date: datetime | None = None
    rating: int | None = None


def resource_is_raw(resource: Any) -> bool:
    """Return ``True`` when a resource looks like a RAW image."""

    resource_type = (getattr(resource, "type", None) or "").lower()
    if "raw" in resource_type:
        return True
    suffix = Path(getattr(resource, "filename", "")).suffix.lower()
    return suffix in RAW_EXTENSIONS


def apply_align_raw_policy(resources: dict[str, Any], policy: str) -> dict[str, Any]:
    """Return a resource mapping with RAW+JPEG original/alternative aligned."""

    aligned = dict(resources)
    if policy == "as-is":
        return aligned

    original = aligned.get("original")
    alternative = aligned.get("alternative")
    if original is None or alternative is None:
        return aligned

    original_is_raw = resource_is_raw(original)
    alternative_is_raw = resource_is_raw(alternative)
    if (
        policy == "original"
        and alternative_is_raw
        and not original_is_raw
        or policy == "alternative"
        and original_is_raw
        and not alternative_is_raw
    ):
        aligned["original"], aligned["alternative"] = alternative, original
    return aligned


def set_exif_datetime_if_missing(
    path: Path, taken_at: datetime | None, *, strict: bool = False
) -> None:
    """Fill missing JPEG date tags without replacing existing EXIF metadata.

    Strict mode raises on unsafe, malformed or impossible edits before sync
    publishes the staging file. Other media formats are intentionally untouched.
    """
    if path.suffix.lower() not in {".jpg", ".jpeg"}:
        return
    try:
        data = path.read_bytes()
        updated = update_exif_datetime(jpeg_bytes=data, taken_at=taken_at)
        if updated != data and path.write_bytes(updated) != len(updated):
            raise OSError("Incomplete EXIF write")
    except OSError:
        if strict:
            raise
        LOGGER.debug("Failed to update EXIF datetime on %s", path, exc_info=True)


def verified_xmp_sidecar(path: Path, asset_record: Any) -> bool:
    """Require the current export without parsing arbitrary local XML."""
    sidecar = path.with_name(f"{path.name}.xmp")
    try:
        metadata = build_xmp_metadata(asset_record)
        if metadata is None:
            return False
        if (
            metadata.create_date is None
            and record_field_value(asset_record, "assetDate") is not None
        ):
            return False
        expected = _xmp_bytes(metadata, require_lossless=True)
        # Serialization alone can leave invalid XML control characters.
        ElementTree.fromstring(expected)
        before = sidecar.lstat()
        if not stat.S_ISREG(before.st_mode) or before.st_size != len(expected):
            return False
        with sidecar.open("rb") as handle:
            if handle.read(len(expected) + 1) != expected:
                return False
        after = sidecar.lstat()
        return (
            os.path.samestat(before, after) and before.st_ctime_ns == after.st_ctime_ns
        )
    except (OSError, ValueError, OverflowError, ElementTree.ParseError):
        return False


# XML 1.0 Char excludes controls other than tab, newline and carriage return.
_INVALID_XML = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")


def _xmp_bytes(metadata: PhotoXmpMetadata, *, require_lossless: bool = False) -> bytes:
    root = _render_xmp_xml(metadata)
    for element in root.iter():
        if element.text and _INVALID_XML.search(element.text):
            if require_lossless:
                raise ValueError("Invalid XML character in Photos metadata")
            element.text = _INVALID_XML.sub("\ufffd", element.text)
    data: bytes = ElementTree.tostring(root, encoding="utf-8", xml_declaration=True)
    return data


def write_xmp_sidecar(
    *,
    path: Path,
    asset_record: Any,
    dry_run: bool,
) -> None:
    """Write a generated XMP sidecar only if the destination is unoccupied."""

    metadata = build_xmp_metadata(asset_record)
    if metadata is None:
        return

    sidecar_path = path.with_name(f"{path.name}.xmp")
    if dry_run or sidecar_path.exists() or sidecar_path.is_symlink():
        return

    data = _xmp_bytes(metadata)
    fd, temporary = _create_temporary_xmp(path.parent)
    try:
        _write_exclusive_fd(fd, data)
        try:
            os.link(temporary, sidecar_path)
        except FileExistsError:
            # Another writer created a sidecar after the initial check.
            return
        except OSError as exc:
            if exc.errno not in {
                errno.EPERM,
                errno.EOPNOTSUPP,
                errno.ENOTSUP,
                errno.ENOSYS,
                errno.EACCES,
            }:
                raise
            # Filesystems without hard-link support (e.g. exFAT, some network
            # mounts): exclusive creation still refuses occupied paths.
            _write_exclusive_path(sidecar_path, data)
    finally:
        with suppress(FileNotFoundError):
            os.unlink(temporary)


def _create_temporary_xmp(directory: Path) -> tuple[int, Path]:
    """Create a staged temp file with normal umask-derived permissions."""

    candidate = directory / f".pyicloud-xmp-{secrets.token_hex(16)}"
    fd = os.open(candidate, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666)
    return fd, candidate


def _write_exclusive_fd(fd: int, data: bytes) -> None:
    """Write and flush staged sidecar content through an open descriptor."""

    with os.fdopen(fd, "wb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())


def _write_exclusive_path(path: Path, data: bytes) -> None:
    """Publish a sidecar only when the destination does not exist."""

    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666)
    except FileExistsError:
        # Another writer created a sidecar after the initial check.
        return
    identity = os.fstat(fd)
    try:
        _write_exclusive_fd(fd, data)
    except BaseException:
        with suppress(OSError):
            current = os.stat(path, follow_symlinks=False)
            if (current.st_dev, current.st_ino) == (
                identity.st_dev,
                identity.st_ino,
            ):
                os.unlink(path)
        raise


def build_xmp_metadata(asset_record: Any) -> PhotoXmpMetadata | None:
    """Build an XMP metadata payload from a CloudKit asset record."""

    if asset_record is None:
        return None

    title = decode_encrypted_text(asset_record, "captionEnc")
    description = decode_encrypted_text(asset_record, "extendedDescEnc")
    orientation = _extract_orientation(asset_record)
    keywords = _extract_keywords(asset_record)
    location = _extract_location(asset_record)
    create_date = _extract_create_date(asset_record)
    rating = _extract_rating(asset_record)
    asset_subtype = record_field_value(asset_record, "assetSubtypeV2")
    make = "Screenshot" if asset_subtype == 3 else None
    digital_source_type = "screenCapture" if asset_subtype == 3 else None

    return PhotoXmpMetadata(
        toolkit=PYICLOUD_XMP_TOOLKIT,
        title=title,
        description=description,
        orientation=orientation,
        make=make,
        digital_source_type=digital_source_type,
        keywords=keywords,
        gps_altitude=location.get("altitude"),
        gps_latitude=location.get("latitude"),
        gps_longitude=location.get("longitude"),
        gps_speed=location.get("speed"),
        gps_timestamp=location.get("timestamp"),
        create_date=create_date,
        rating=rating,
    )


def _decode_field_bytes(record: Any, field_name: str) -> bytes | None:
    value = record_field_value(record, field_name)
    if value is None:
        return None
    if isinstance(value, bytes):
        raw = value
    elif isinstance(value, str):
        raw = value.encode("ascii")
    else:
        return None
    try:
        return base64.b64decode(raw)
    except Exception:
        return raw


def _extract_orientation(asset_record: Any) -> int | None:
    raw = _decode_field_bytes(asset_record, "adjustmentSimpleDataEnc")
    if not raw or raw.startswith((b"crdt", b"bplist00")):
        return None
    try:
        adjustments = json.loads(zlib.decompress(raw, -zlib.MAX_WBITS))
    except Exception:
        return None
    metadata = adjustments.get("metadata")
    if not isinstance(metadata, dict):
        return None
    orientation = metadata.get("orientation")
    return orientation if isinstance(orientation, int) else None


def _extract_keywords(asset_record: Any) -> list[str] | None:
    raw = _decode_field_bytes(asset_record, "keywordsEnc")
    if not raw:
        return None
    try:
        value = plistlib.loads(raw)
    except Exception:
        return None
    if not isinstance(value, list):
        return None
    return [str(item) for item in value]


def _extract_location(asset_record: Any) -> dict[str, Any]:
    raw = _decode_field_bytes(asset_record, "locationEnc")
    if not raw:
        return {}
    try:
        location = plistlib.loads(raw)
    except Exception:
        return {}
    if not isinstance(location, dict):
        return {}
    timestamp = location.get("timestamp")
    if timestamp is not None and not isinstance(timestamp, datetime):
        timestamp = None
    return {
        "altitude": _maybe_float(location.get("alt")),
        "latitude": _maybe_float(location.get("lat")),
        "longitude": _maybe_float(location.get("lon")),
        "speed": _maybe_float(location.get("speed")),
        "timestamp": timestamp,
    }


def _uses_capture_offset(record: Any, value: Any) -> bool:
    # Typed CloudKit TIMESTAMP fields have already been decoded from epoch
    # milliseconds into UTC datetimes. A plain datetime may have its own zone.
    return (isinstance(value, (int, float)) and not isinstance(value, bool)) or (
        isinstance(record, CKRecord)
        and isinstance(record.fields.get_field("assetDate"), CKTimestampField)
    )


def capture_datetime_with_offset(
    captured: datetime, record: Any, *, strict: bool = False
) -> datetime | None:
    """Apply the historical CloudKit read offset in seconds east of UTC.

    For EXIF, an invalid offset leaves the known capture timestamp intact.
    Lossless XMP verification instead rejects invalid offset metadata.
    """
    if record is None or not _uses_capture_offset(
        record, record_field_value(record, "assetDate")
    ):
        return captured
    offset = record_field_value(record, "timeZoneOffset")
    if offset is None:
        return captured
    if isinstance(offset, bool) or not isinstance(offset, (int, float)):
        return None if strict else captured
    try:
        seconds = int(offset)
        if seconds != offset:
            raise ValueError("Fractional capture offset")
        zone = timezone(timedelta(seconds=seconds))
        # Apple's stored asset offsets use seconds, unlike upload requests.
        source = (
            captured
            if captured.tzinfo is not None
            else captured.replace(tzinfo=timezone.utc)
        )
        return source.astimezone(zone)
    except (OverflowError, OSError, ValueError):
        return None if strict else captured


def _extract_create_date(asset_record: Any) -> datetime | None:
    asset_date = record_field_value(asset_record, "assetDate")
    if isinstance(asset_date, datetime):
        captured = asset_date
    elif isinstance(asset_date, bool) or not isinstance(asset_date, (int, float)):
        return None
    else:
        try:
            captured = datetime.fromtimestamp(asset_date / 1000.0, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    return capture_datetime_with_offset(captured, asset_record, strict=True)


def _extract_rating(asset_record: Any) -> int | None:
    if record_field_value(asset_record, "isHidden") == 1:
        return -1
    if record_field_value(asset_record, "isDeleted") == 1:
        return -1
    if record_field_value(asset_record, "isFavorite") == 1:
        return 5
    return None


def _maybe_float(value: Any) -> float | None:
    if isinstance(value, (int, float)):
        return float(value)
    return None


def _render_xmp_xml(metadata: PhotoXmpMetadata) -> ElementTree.Element:  # noqa: S3776
    xml_doc = ElementTree.Element(
        "x:xmpmeta",
        {"xmlns:x": "adobe:ns:meta/", "x:xmptk": metadata.toolkit},
    )
    rdf = ElementTree.SubElement(
        xml_doc,
        "rdf:RDF",
        {"xmlns:rdf": "http://www.w3.org/1999/02/22-rdf-syntax-ns#"},
    )

    description_dc = ElementTree.Element(
        RDF_DESCRIPTION,
        {
            RDF_ABOUT: "",
            "xmlns:dc": "http://purl.org/dc/elements/1.1/",
        },
    )
    description_exif = ElementTree.Element(
        RDF_DESCRIPTION,
        {
            RDF_ABOUT: "",
            "xmlns:exif": "http://ns.adobe.com/exif/1.0/",
        },
    )
    description_iptc = ElementTree.Element(
        RDF_DESCRIPTION,
        {
            RDF_ABOUT: "",
            "xmlns:Iptc4xmpExt": IPTC_EXT_NS,
        },
    )
    description_photoshop = ElementTree.Element(
        RDF_DESCRIPTION,
        {
            RDF_ABOUT: "",
            "xmlns:photoshop": "http://ns.adobe.com/photoshop/1.0/",
        },
    )
    description_tiff = ElementTree.Element(
        RDF_DESCRIPTION,
        {
            RDF_ABOUT: "",
            "xmlns:tiff": "http://ns.adobe.com/tiff/1.0/",
        },
    )
    description_xmp = ElementTree.Element(
        RDF_DESCRIPTION,
        {
            RDF_ABOUT: "",
            "xmlns:xmp": "http://ns.adobe.com/xap/1.0/",
        },
    )

    if metadata.title:
        ElementTree.SubElement(description_dc, "dc:title").text = metadata.title
    if metadata.description:
        ElementTree.SubElement(
            description_dc, "dc:description"
        ).text = metadata.description
    if metadata.keywords:
        subject = ElementTree.SubElement(description_dc, "dc:subject")
        seq = ElementTree.SubElement(subject, "rdf:Seq")
        for keyword in metadata.keywords:
            ElementTree.SubElement(seq, "rdf:li").text = keyword

    if metadata.orientation is not None:
        ElementTree.SubElement(description_tiff, "tiff:Orientation").text = str(
            metadata.orientation
        )
    if metadata.make:
        ElementTree.SubElement(description_tiff, "tiff:Make").text = metadata.make
    if metadata.digital_source_type:
        ElementTree.SubElement(
            description_iptc,
            "Iptc4xmpExt:DigitalSourceType",
        ).text = metadata.digital_source_type

    if metadata.gps_altitude is not None:
        ElementTree.SubElement(description_exif, "exif:GPSAltitude").text = str(
            metadata.gps_altitude
        )
    if metadata.gps_latitude is not None:
        ElementTree.SubElement(description_exif, "exif:GPSLatitude").text = str(
            metadata.gps_latitude
        )
    if metadata.gps_longitude is not None:
        ElementTree.SubElement(description_exif, "exif:GPSLongitude").text = str(
            metadata.gps_longitude
        )
    if metadata.gps_speed is not None:
        ElementTree.SubElement(description_exif, "exif:GPSSpeed").text = str(
            metadata.gps_speed
        )
    if metadata.gps_timestamp is not None:
        ElementTree.SubElement(
            description_exif, "exif:GPSTimeStamp"
        ).text = metadata.gps_timestamp.strftime("%Y-%m-%dT%H:%M:%S%z")

    if metadata.create_date is not None:
        timestamp = metadata.create_date.strftime("%Y-%m-%dT%H:%M:%S%z")
        ElementTree.SubElement(description_xmp, "xmp:CreateDate").text = timestamp
        ElementTree.SubElement(
            description_photoshop,
            "photoshop:DateCreated",
        ).text = timestamp

    if metadata.rating is not None:
        ElementTree.SubElement(description_xmp, "xmp:Rating").text = str(
            metadata.rating
        )

    for description in (
        description_dc,
        description_exif,
        description_iptc,
        description_photoshop,
        description_tiff,
        description_xmp,
    ):
        if len(list(description)) > 0:
            rdf.append(description)

    return xml_doc
