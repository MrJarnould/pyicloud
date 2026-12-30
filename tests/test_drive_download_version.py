"""Private Drive token identity and range continuation regression tests."""

import base64
import json
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import patch
from urllib.parse import urlsplit

import pytest
from requests import PreparedRequest, Response, Session

from pyicloud.mcp.content import DownloadState, download_chunk
from pyicloud.mcp.context import BoundedAdapter, ToolFailure
from pyicloud.services._drive_download_version import DriveDownloadVersion
from pyicloud.services.drive import CLOUD_DOCS_ZONE, DriveNode, DriveService
from tests.test_mcp_content import content_for, response

DOCUMENT = "fixture"
SIGNATURE = "a" * 32
REFERENCE = "b" * 32
HOST = "content.icloud-content.com"
BODY = b"abcdefghijk"


def discovery(query: str = "first") -> dict[str, Any]:
    """Ordinary data token with volatile query credentials."""
    return {
        "document_id": DOCUMENT,
        "double_etag": "1::2",
        "data_token": {
            "signature": SIGNATURE,
            "reference_signature": REFERENCE,
            "url": f"https://{HOST}/B/{SIGNATURE}{REFERENCE}/fixture.bin?q={query}",
        },
    }


def evidence(data: dict[str, Any]) -> DriveDownloadVersion | None:
    """Extract the version using the same pure parser as the SDK."""
    token = data["data_token"]
    return DriveDownloadVersion.from_token(DOCUMENT, data, token, token["url"])


def test_version_discards_query_credentials() -> None:
    """Rediscovery may replace query credentials without changing identity."""
    first = evidence(discovery("first"))
    assert first is not None
    assert first == evidence(discovery("second"))
    assert "first" not in repr(first)
    assert SIGNATURE not in repr(first)


@pytest.mark.parametrize(
    "field,value",
    [
        ("document_id", None),
        ("document_id", "other"),
        ("double_etag", None),
        ("double_etag", "bad revision"),
        ("double_etag", "x" * 513),
        ("signature", None),
        ("signature", "short"),
        ("signature", "é" * 32),
        ("reference_signature", None),
        ("reference_signature", ""),
        ("reference_signature", "x" * 1025),
        ("url", None),
        ("url", "http://content.icloud-content.com/B/" + SIGNATURE + "/file"),
        ("url", "https:///B/" + SIGNATURE + "/file"),
        ("url", "https://user@content.icloud-content.com/B/" + SIGNATURE + "/file"),
        ("url", "https://content.icloud-content.com:444/B/" + SIGNATURE + "/file"),
        ("url", "https://content.icloud-content.com:invalid/B/" + SIGNATURE + "/file"),
        ("url", "https://content.icloud-content.com/B/" + SIGNATURE + "/file#frag"),
        ("url", "https://content.icloud-content.com/B/" + SIGNATURE),
        ("url", "https://content.icloud-content.com/file?q=" + SIGNATURE),
        ("url", "https://content.icloud-content.com/B/" + SIGNATURE + "/" + "x" * 4096),
    ],
)
def test_incomplete_or_unbound_version_is_rejected(field: str, value: Any) -> None:
    """Never infer identity from filenames, queries or incomplete discovery fields."""
    data = discovery()
    target = data if field in {"document_id", "double_etag"} else data["data_token"]
    target[field] = value
    assert evidence(data) is None


@pytest.mark.parametrize("padded_signature", [True, False])
@pytest.mark.parametrize("padded_path", [True, False])
def test_url_safe_content_signature_matches_equivalent_bytes(
    padded_signature: bool, padded_path: bool
) -> None:
    """Real Drive tokens may use standard Base64 and URL-safe content paths."""
    raw = bytes([251, 255, 254]) * 8 + b"x"
    signature = base64.b64encode(raw).decode("ascii")
    encoded = base64.urlsafe_b64encode(raw).decode("ascii")
    assert signature != encoded
    if not padded_signature:
        signature = signature.rstrip("=")
    if not padded_path:
        encoded = encoded.rstrip("=")
    data = discovery()
    token = data["data_token"]
    token["signature"] = signature
    token["url"] = f"https://{HOST}/B/{encoded}{REFERENCE}/fixture.bin?q=first"
    first = evidence(data)
    assert first is not None
    token["url"] = token["url"].replace("q=first", "q=second")
    assert evidence(data) == first
    assert first.signature == signature


@pytest.mark.parametrize(
    "location",
    [
        "filename",
        "query",
        "substring",
        "wrong_bytes",
        "bad_canonical_form",
        "wrong_padding",
        "short_decoded",
    ],
)
def test_url_safe_signature_must_be_exact_route_prefix(location: str) -> None:
    """Do not allow encoded signatures outside the version-addressed route."""
    raw = bytes([251, 255, 254]) * 8 + b"x"
    signature = base64.b64encode(raw).decode("ascii")
    encoded = base64.urlsafe_b64encode(raw).decode("ascii")
    path = f"/B/{encoded}{REFERENCE}/file"
    if location == "filename":
        path = f"/B/other/{encoded}"
    elif location == "query":
        path = f"/B/other/file?q={encoded}"
    elif location == "substring":
        path = f"/B/prefix{encoded}{REFERENCE}/file"
    elif location == "wrong_bytes":
        path = f"/B/A{encoded[1:]}{REFERENCE}/file"
    elif location == "bad_canonical_form":
        # The final sextet has nonzero padding bits but decodes to the same bytes.
        signature = signature[:-3] + "B=="
    elif location == "wrong_padding":
        signature += "="
    elif location == "short_decoded":
        raw = bytes([251, 255, 254]) * 3 + b"x"
        signature = base64.b64encode(raw).decode("ascii")
        encoded = base64.urlsafe_b64encode(raw).decode("ascii")
        path = f"/B/{encoded}{REFERENCE}/file"
    data = discovery()
    data["data_token"].update(signature=signature, url=f"https://{HOST}{path}")
    assert evidence(data) is None


def test_requested_document_and_validated_url_must_match() -> None:
    """The evidence must refer to the requested document and dispatched URL."""
    data = discovery()
    token = data["data_token"]
    assert DriveDownloadVersion.from_token("", data, token, token["url"]) is None
    assert DriveDownloadVersion.from_token(DOCUMENT, data, token, "https://x") is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        "none",
        "encoded",
        "encoded_signature",
        "revision",
        "signature",
        "reference",
        "path",
        "host",
        "document",
        "missing",
        "package",
        "status",
        "shared",
        "weak",
        "strong",
    ],
)
async def test_real_private_drive_download_version(change: str) -> None:
    """Bind actual SDK token discovery and exact HTTP range dispatch."""
    session = Session()
    session.trust_env = False
    session.mount("https://", BoundedAdapter(30))
    drive = DriveService(
        "https://drive.icloud.com", "https://docs.icloud.com", cast(Any, session), {}
    )
    client = SimpleNamespace(session=session, drive=drive)
    tools = content_for(client)
    node = DriveNode(
        drive,
        {
            "type": "FILE",
            "zone": CLOUD_DOCS_ZONE,
            "docwsid": DOCUMENT,
            "drivewsid": f"FILE::{CLOUD_DOCS_ZONE}::{DOCUMENT}",
            "name": "fixture.bin",
            "size": len(BODY),
        },
    )
    handle = tools.additional.remember("drive-file", node)
    lookups = 0
    ranges: list[str] = []
    matches: list[str | None] = []
    modified = False

    def offline(request: PreparedRequest, **_kwargs: Any) -> Response:
        nonlocal lookups
        reply = Response()
        reply.status_code = 200
        reply.request = request
        reply.url = request.url or ""
        if urlsplit(reply.url).path.endswith("/download/by_id"):
            assert "Range" not in request.headers
            lookups += 1
            data = discovery(str(lookups))
            token = data["data_token"]
            if change in {"encoded", "encoded_signature"}:
                raw = bytes([251, 255, 254]) * 8 + (
                    b"y" if modified and change == "encoded_signature" else b"x"
                )
                token["signature"] = base64.b64encode(raw).decode("ascii")
                token["url"] = token["url"].replace(
                    SIGNATURE, base64.urlsafe_b64encode(raw).decode("ascii")
                )
            if modified:
                if change == "revision":
                    data["double_etag"] = "2::2"
                elif change == "signature":
                    token["signature"] = "c" * 32
                    token["url"] = token["url"].replace(SIGNATURE, "c" * 32)
                elif change == "reference":
                    token["reference_signature"] = "c" * 32
                elif change == "path":
                    token["url"] = token["url"].replace("/B/", "/other/")
                elif change == "host":
                    token["url"] = token["url"].replace(
                        HOST, "other.icloud-content.com"
                    )
                elif change == "document":
                    data["document_id"] = "other"
                elif change == "missing":
                    del token["reference_signature"]
                elif change == "package":
                    data["package_token"] = data.pop("data_token")
                elif change == "status":
                    reply.status_code = 203
            body = json.dumps(data).encode()
        else:
            region = request.headers["Range"]
            ranges.append(region)
            matches.append(request.headers.get("If-Match"))
            first, last = map(int, region.removeprefix("bytes=").split("-"))
            body = BODY[first : last + 1]
            reply.status_code = 206
            reply.headers["Content-Range"] = f"bytes {first}-{last}/{len(BODY)}"
            if change == "weak":
                reply.headers["ETag"] = 'W/"v1"'
            if change == "strong" and modified:
                reply.headers["ETag"] = '"v1"'
        reply.headers["Content-Length"] = str(len(body))
        vars(reply).update(_content=body, _content_consumed=True)
        return reply

    try:
        if change == "shared":
            node.data["shareID"] = "share"
        with patch("requests.adapters.HTTPAdapter.send", side_effect=offline):
            first = await tools.file("drive", handle, 0, 4)
            if change in {"shared", "weak"}:
                assert first.error == "download_requires_strong_etag"
                assert not first.records
                return
            assert first.error is None, first.error
            token = first.records[0]["transfer_token"]
            assert first.records[0]["total_size"] == len(BODY)
            assert first.records[0]["next_offset"] == 4
            modified = True
            second = await tools.file("drive", handle, 4, 4, transfer_token=token)
            if change not in {"none", "encoded", "strong"}:
                assert second.error == "stale_download"
                assert not second.records
                assert ranges == ["bytes=0-3"]
                modified = False
                second = await tools.file("drive", handle, 4, 4, transfer_token=token)
            assert second.error is None, second.error
            final = await tools.file("drive", handle, 8, 4, transfer_token=token)
            assert final.error is None, final.error
            assert final.complete
            assert final.records[0]["next_offset"] is None
            assert all(
                item.records[0]["transfer_token"] == token
                for item in (first, second, final)
            )
            assert (
                b"".join(
                    base64.b64decode(item.records[0]["data_base64"])
                    for item in (first, second, final)
                )
                == BODY
            )
            assert ranges == ["bytes=0-3", "bytes=4-7", "bytes=8-10"]
            assert matches == [None, None, '"v1"' if change == "strong" else None]
            assert lookups == (3 if change in {"none", "encoded", "strong"} else 4)
    finally:
        session.close()


def test_version_must_match_at_response_boundary() -> None:
    """Missing or changed evidence cannot advance an established transfer."""
    version = evidence(discovery())
    assert version is not None
    state = DownloadState(None, drive_version=version, total_size=8)
    reply = response(206, b"abcd", **{"Content-Range": "bytes 4-7/8"})
    with pytest.raises(ToolFailure, match="stale_download"):
        download_chunk(state, reply, 4, 4, "file")
    reply.close.assert_called_once()
