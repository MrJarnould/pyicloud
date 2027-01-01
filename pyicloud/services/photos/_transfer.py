"""Photos CDN streaming and optional revision-bound partial downloads."""

from __future__ import annotations

import base64
from collections.abc import Generator, Iterator
from contextlib import ExitStack, closing, contextmanager
import hashlib
import json
import os
from pathlib import Path
import stat
import tempfile
from typing import Any, BinaryIO
from urllib.parse import unquote, urlsplit

from requests import Response
from requests.exceptions import (
    ChunkedEncodingError,
    ContentDecodingError,
    ProxyError,
    RequestException,
    SSLError,
    Timeout,
)
from requests.exceptions import ConnectionError as RequestConnectionError

from pyicloud.session import PyiCloudSession

from .exceptions import (
    PhotosApiError,
    PhotosAuthError,
    PhotosRateLimited,
    PhotosTransferError,
)
from .models import PhotoResource

_BLOCK = 65536
_DIGEST = 32


def _signed_route(resource: PhotoResource) -> str | None:
    """Match the CloudKit fingerprint to the content segment, never the query."""
    fingerprint = resource.checksum
    if (
        not isinstance(fingerprint, str)
        or fingerprint != resource.file_checksum
        or not resource.url
        or not resource.size
        or resource.size < 1
    ):
        return None
    try:
        raw = base64.b64decode(fingerprint, validate=True)
        route = urlsplit(resource.url)
        if (
            route.scheme != "https"
            or not route.hostname
            or route.port not in (443, None)
            or route.username is not None
        ):
            return None
    except ValueError:
        return None
    if len(raw) < 16 or base64.b64encode(raw).decode() != fingerprint:
        return None
    signature = base64.urlsafe_b64encode(raw).decode().rstrip("=")
    if not any(
        unquote(part).startswith(signature) for part in route.path.split("/")[:-1]
    ):
        return None
    return route.hostname


def checkpoint(
    directory: Path | None,
    resource: PhotoResource,
    *,
    account: str | None,
    zone: dict[str, Any] | None,
    scope: str,
    asset: str,
    master: str,
) -> Path | None:
    """Derive a cache filename without persisting account details or CDN tokens."""
    if (
        directory is None
        or not account
        or not zone
        or not zone.get("zoneName")
        or not asset
        or not master
    ):
        return None
    host = _signed_route(resource)
    if not host:
        return None
    identity = [
        account,
        zone,
        scope,
        asset,
        master,
        resource.key,
        resource.type,
        resource.size,
        resource.checksum,
        host,
    ]
    key = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
    if directory.is_symlink():
        raise PhotosApiError("Invalid Photos resume directory.")
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if directory.is_symlink() or not directory.is_dir():
        raise PhotosApiError("Invalid Photos resume directory.")
    return directory / f"{key}.part"


def _prefix(file: BinaryIO, total: int, key: bytes) -> int:
    """Check a saved prefix before issuing a range request."""
    size = os.fstat(file.fileno()).st_size - _DIGEST
    if not 0 < size < total:
        return 0
    expected = file.read(_DIGEST)
    digest = hashlib.sha256(key)
    for chunk in iter(lambda: file.read(_BLOCK), b""):
        digest.update(chunk)
    file.seek(_DIGEST)
    return size if digest.digest() == expected else 0


@contextmanager
def _saved(path: Path | None, total: int) -> Generator[tuple[BinaryIO | None, int]]:
    with ExitStack() as stack:
        handle = None
        offset = 0
        if path is not None and (path.is_symlink() or path.exists()):
            if not stat.S_ISREG(path.lstat().st_mode):
                raise PhotosApiError("Invalid Photos partial file.")
            handle = stack.enter_context(path.open("rb"))
            offset = _prefix(handle, total, path.name.encode())
        yield handle, offset


def _length(response: Response, offset: int, total: int | None) -> int:
    headers = response.headers
    if headers.get("Content-Encoding", "identity").strip().lower() != "identity":
        raise PhotosTransferError("Encoded Photos response.")
    length = headers.get("Content-Length")
    transfer = headers.get("Transfer-Encoding")
    if transfer is not None and (
        length is not None or transfer.strip().lower() != "chunked"
    ):
        raise PhotosTransferError("Conflicting Photos response framing.")
    if length is not None:
        if not length.isascii() or not length.isdecimal() or len(length) > 20:
            raise PhotosTransferError("Invalid Photos content length.")
        if total is None:
            total = int(length)
        if int(length) != total - offset:
            raise PhotosTransferError("Photos content length mismatch.")
    if not total or total <= offset:
        raise PhotosTransferError("Missing or invalid Photos download size.")
    expected = f"bytes {offset}-{total - 1}/{total}" if offset else None
    if (
        response.status_code != (206 if offset else 200)
        or headers.get("Content-Range") != expected
    ):
        raise PhotosTransferError("Unexpected Photos response range.")
    return total


class _Incomplete(PhotosTransferError):
    """The transfer stopped before the advertised length."""


def _body(
    response: Response, saved: BinaryIO | None, offset: int, total: int
) -> Generator[bytes]:
    if offset and saved is not None:
        digest = hashlib.sha256(Path(str(saved.name)).name.encode())
        saved.seek(0)
        expected = saved.read(_DIGEST)
        remaining = offset
        while remaining:
            chunk = saved.read(min(_BLOCK, remaining))
            if not chunk:
                raise PhotosApiError("Photos partial file truncated.")
            remaining -= len(chunk)
            digest.update(chunk)
            yield chunk
        if digest.digest() != expected:
            raise PhotosApiError("Photos partial file changed.")
    for chunk in response.iter_content(chunk_size=_BLOCK):
        if not chunk:
            continue
        offset += len(chunk)
        if offset > total:
            raise PhotosTransferError("Photos download exceeded its expected size.")
        yield chunk
    if offset != total:
        raise _Incomplete("Incomplete Photos download.")


@contextmanager
def _receive(
    session: PyiCloudSession, resource: PhotoResource, path: Path | None
) -> Generator[Generator[bytes]]:
    with _saved(path, resource.size or 0) as (saved, offset):
        headers = {"Accept-Encoding": "identity"}
        if offset:
            headers["Range"] = f"bytes={offset}-"
        response = session.request_raw(
            "GET",
            resource.url or "",
            stream=True,
            headers=headers,
            timeout=60,
            allow_redirects=path is None,
        )
        with closing(response):
            code = response.status_code
            if code in {401, 403}:
                raise PhotosAuthError("Photos download access denied.")
            if code == 429:
                raise PhotosRateLimited("Photos download rate limited.")
            if code >= 400:
                raise PhotosApiError(
                    f"Photos download returned HTTP {code}.", status=code
                )
            if code == 200:
                offset = 0
            total = _length(response, offset, resource.size)
            yield _body(response, saved, offset, total)


def _transfer(
    session: PyiCloudSession, resource: PhotoResource, path: Path | None
) -> Generator[bytes]:
    try:
        with _receive(session, resource, path) as body:
            yield from body
    except PhotosApiError as exc:
        if exc.status != 416 or path is None:
            raise
        with _receive(session, resource, None) as retry:
            yield from retry


def _cache(chunks: Iterator[bytes], path: Path, size: int) -> Generator[bytes]:
    """Only replace private cache entries, never write through an existing inode."""
    fd, name = tempfile.mkstemp(dir=path.parent)
    digest = hashlib.sha256(path.name.encode())
    count = 0
    try:
        with os.fdopen(fd, "wb") as file:
            file.write(bytes(_DIGEST))
            try:
                for chunk in chunks:
                    file.write(chunk)
                    digest.update(chunk)
                    count += len(chunk)
                    yield chunk
            finally:
                if 0 < count < size:
                    file.seek(0)
                    file.write(digest.digest())
                    file.flush()
                    os.fsync(file.fileno())
        path.unlink(missing_ok=True)
    except (RequestException, KeyboardInterrupt, GeneratorExit, _Incomplete):
        if 0 < count < size:
            os.replace(name, path)
        raise
    finally:
        Path(name).unlink(missing_ok=True)


def stream(
    session: PyiCloudSession, resource: PhotoResource, path: Path | None
) -> Generator[bytes]:
    """Stream one rendition, replaying only validated bytes from a private cache."""
    try:
        with closing(_transfer(session, resource, path)) as chunks:
            if path is None:
                yield from chunks
            else:
                yield from _cache(chunks, path, resource.size or 0)
    except (ProxyError, SSLError):
        raise PhotosApiError("Photos secure connection failed.") from None
    except (
        ChunkedEncodingError,
        RequestConnectionError,
        ContentDecodingError,
        Timeout,
    ):
        raise PhotosTransferError("Photos transfer interrupted.") from None
    except RequestException:
        raise PhotosApiError("Photos transfer request failed.") from None
