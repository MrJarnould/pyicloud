"""Photos streaming and partial transfer recovery."""

# pylint: disable=protected-access
from __future__ import annotations

import base64
from collections.abc import Generator
from dataclasses import replace
from pathlib import Path
import tempfile
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from requests.exceptions import ConnectionError as TransferError
from requests.exceptions import InvalidURL, SSLError

from pyicloud.common.cloudkit import CKRecord
from pyicloud.services.photos import (
    PhotoAsset,
    PhotoLibrary,
    PhotoResource,
    PhotosApiError,
    PhotosAuthError,
    PhotosRateLimited,
    PhotosServiceException,
)
from pyicloud.services.photos.exceptions import PhotosTransferError

_SIG = base64.b64encode(bytes(range(235, 255))).decode()
_ROUTE = base64.urlsafe_b64encode(bytes(range(235, 255))).decode().rstrip("=")
_URL = f"https://example.invalid/a/{_ROUTE}suffix/image?token=private"


def _asset() -> Any:
    service = MagicMock()
    service.params = {"dsid": "account"}
    library = MagicMock(spec=PhotoLibrary)
    library.zone_id = {"zoneName": "PrimarySync"}
    library.scope = "private"
    asset: Any = PhotoAsset(
        service,
        CKRecord(recordName="master", recordType="CPLMaster"),
        CKRecord(recordName="asset", recordType="CPLAsset"),
        library=library,
    )
    asset._resources = {
        "original": PhotoResource(
            "original",
            "image",
            _URL,
            6,
            "public.jpeg",
            checksum=_SIG,
            file_checksum=_SIG,
        )
    }
    return asset


def _response(code: int, *chunks: bytes, **headers: str) -> Any:
    response = MagicMock(status_code=code, headers=headers)
    response.iter_content.return_value = iter(chunks)
    return response


@pytest.fixture(name="folder")
def cache_folder() -> Generator[Path]:
    """Confine partial downloads to the test sandbox."""
    with tempfile.TemporaryDirectory(
        dir=Path(tempfile.gettempdir()) / "python-test-results"
    ) as directory:
        folder = Path(directory)
        try:
            yield folder
        finally:
            for item in folder.iterdir():
                item.unlink()


def _interrupt(asset: Any, folder: Path) -> Path:
    first = _response(200, b"abc", b"def")
    asset._service.session.request_raw.return_value = first
    stream = asset.download_stream(resume_dir=folder)
    assert next(stream) == b"abc"
    stream.close()
    first.close.assert_called_once()
    (partial,) = folder.iterdir()
    assert b"private" not in partial.read_bytes()
    return partial


@pytest.mark.parametrize("code", [200, 206, 416])
def test_resume(folder: Path, code: int) -> None:
    """A full response replaces the prefix and a rejected range restarts once."""
    asset = _asset()
    _interrupt(asset, folder)
    request = asset._service.session.request_raw
    full = _response(200, b"", b"abcdef")
    partial = _response(
        206, b"def", **{"Content-Range": "bytes 3-5/6", "Content-Length": "3"}
    )
    request.side_effect = {200: [full], 206: [partial], 416: [_response(416), full]}[
        code
    ]
    assert b"".join(asset.download_stream(resume_dir=folder)) == b"abcdef"
    assert request.call_args_list[1].kwargs["headers"]["Range"] == "bytes=3-"
    if code == 416:
        assert "Range" not in request.call_args.kwargs["headers"]
    assert not list(folder.iterdir())


@pytest.mark.parametrize(
    "change",
    [
        "short",
        "oversized",
        "corrupt",
        "asset",
        "account",
        "zone",
        "version",
        "checksum",
    ],
)
def test_restart(folder: Path, change: str) -> None:
    """Invalid partials and unrelated revisions cannot be appended."""
    asset = _asset()
    partial = _interrupt(asset, folder)
    resource = asset.resources["original"]
    if change == "short":
        partial.write_bytes(b"x")
    elif change == "oversized":
        partial.write_bytes(partial.read_bytes() + b"excess")
    elif change == "corrupt":
        partial.write_bytes(partial.read_bytes()[:-1] + b"x")
    elif change == "asset":
        asset._asset_record.recordName = "other"
    elif change == "account":
        asset._service.params["dsid"] = "other"
    elif change == "zone":
        asset._library.zone_id["ownerRecordName"] = "other"
    elif change == "version":
        asset._resources["original"] = replace(resource, key="medium")
    else:
        resource.checksum = "changed"
    request = asset._service.session.request_raw
    request.return_value = _response(200, b"second")
    assert b"".join(asset.download_stream(resume_dir=folder)) == b"second"
    assert "Range" not in request.call_args.kwargs["headers"]


@pytest.mark.parametrize(
    "url",
    [
        "http://example.invalid/test",
        "https://example.invalid/test",
        "https://example.invalid:bad/test",
    ],
)
def test_invalid_route(folder: Path, url: str) -> None:
    """Only content-bound HTTPS paths can create partial files."""
    asset = _asset()
    asset.resources["original"].url = url
    asset._service.session.request_raw.return_value = _response(200, b"a")
    with pytest.raises(PhotosApiError, match="Incomplete"):
        list(asset.download_stream(resume_dir=folder))
    assert not list(folder.iterdir())


@pytest.mark.parametrize(
    "code,headers,body",
    [
        (206, {"Content-Range": "bytes 1-5/6"}, b"def"),
        (206, {"Content-Range": "bytes 3-5/7"}, b"def"),
        (200, {"Content-Range": "bytes 0-5/6"}, b"abcdef"),
        (200, {"Content-Encoding": "gzip"}, b"abcdef"),
        (200, {"Content-Length": "3", "Transfer-Encoding": "chunked"}, b"abc"),
        (200, {"Content-Length": "bad"}, b"abcdef"),
        (200, {"Content-Length": "5"}, b"abcde"),
        (200, {}, b"1234567"),
        (200, {}, b"ab"),
        (416, {}, b""),
    ],
)
def test_bad_framing(
    folder: Path, code: int, headers: dict[str, str], body: bytes
) -> None:
    """Do not publish inconsistent or incomplete responses."""
    asset = _asset()
    _interrupt(asset, folder)
    response = _response(code, body, **headers)
    asset._service.session.request_raw.return_value = response
    with pytest.raises(PhotosApiError):
        list(asset.download_stream(resume_dir=folder))
    assert response.close.called


def test_unknown_size() -> None:
    """Use a trustworthy full length or reject the transfer."""
    asset = _asset()
    asset.resources["original"].size = None
    asset._service.session.request_raw.side_effect = [
        _response(200, b"x"),
        _response(200, b"x", **{"Content-Length": "1"}),
    ]
    with pytest.raises(PhotosApiError):
        list(asset.download_stream())
    assert list(asset.download_stream()) == [b"x"]
    with pytest.raises(PhotosServiceException):
        list(asset.download_stream("missing"))


def test_interrupted_body(folder: Path) -> None:
    """Save network interruptions and recover without persisting request data."""
    asset = _asset()

    def chunks() -> Generator[bytes]:
        yield b"abc"
        raise TransferError("secret")

    response = _response(200)
    response.iter_content.return_value = chunks()
    asset._service.session.request_raw.return_value = response
    with pytest.raises(PhotosApiError, match="interrupted"):
        list(asset.download_stream(resume_dir=folder))
    response.close.assert_called_once()
    assert len(list(folder.iterdir())) == 1


@pytest.mark.parametrize(
    "code,error",
    [(401, PhotosAuthError), (429, PhotosRateLimited), (500, PhotosApiError)],
)
def test_errors(code: int, error: type[Exception]) -> None:
    """No refresh for other error classes."""
    asset = _asset()
    response = _response(code)
    asset._service.session.request_raw.return_value = response
    with pytest.raises(error):
        list(asset.download_stream())
    response.close.assert_called_once()


@pytest.mark.parametrize("status", [200, 410, None])
def test_expiration(status: int | None) -> None:
    """Refresh only once and only before any bytes are returned."""
    asset = _asset()
    asset._service.session.request_raw.side_effect = [
        _response(410),
        _response(status or 410, b"abcdef"),
    ]
    with patch.object(
        asset, "_refresh_download_url", return_value=_URL if status else None
    ) as refresh:
        if status == 200:
            assert list(asset.download_stream()) == [b"abcdef"]
        else:
            with pytest.raises(PhotosApiError):
                list(asset.download_stream())
        refresh.assert_called_once()


def test_redirected_partial(folder: Path) -> None:
    """Do not follow symlinks in checkpoint storage."""
    asset = _asset()
    partial = _interrupt(asset, folder)
    partial.unlink()
    partial.symlink_to(folder / "absent")
    with pytest.raises(PhotosApiError):
        list(asset.download_stream(resume_dir=folder))
    with pytest.raises(PhotosApiError):
        list(asset.download_stream(resume_dir=partial))


@pytest.mark.parametrize("kind", ["ssl", "url"])
def test_fatal_request_errors_are_not_resource_errors(kind: str) -> None:
    """Do not classify certificate or malformed-request errors as recoverable."""
    asset = _asset()
    response = _response(200)

    def chunks() -> Generator[bytes]:
        yield b"abc"
        raise SSLError("secret") if kind == "ssl" else InvalidURL("secret")

    response.iter_content.return_value = chunks()
    asset._service.session.request_raw.return_value = response
    with pytest.raises(PhotosApiError) as error:
        list(asset.download_stream())
    assert not isinstance(error.value, PhotosTransferError)
    assert "secret" not in str(error.value)
    response.close.assert_called_once()
