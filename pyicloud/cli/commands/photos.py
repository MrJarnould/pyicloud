"""Photos commands."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import asdict
from datetime import date, datetime, timedelta, timezone
from functools import partial
from itertools import islice
from pathlib import Path
import sqlite3
import time
from typing import Any

import typer

from pyicloud.base import PyiCloudService
from pyicloud.cli.context import CLIAbort, CLIState, get_state, service_call
from pyicloud.cli.normalize import (
    normalize_album,
    normalize_photo,
    normalize_photo_change,
    normalize_photo_details,
    normalize_photo_library,
    normalize_photo_sync_result,
    normalize_sync_cursor,
)
from pyicloud.cli.options import (
    DEFAULT_LOG_LEVEL,
    DEFAULT_OUTPUT_FORMAT,
    HttpProxyOption,
    HttpsProxyOption,
    LogLevelOption,
    NoVerifySslOption,
    OutputFormatOption,
    SessionDirOption,
    UsernameOption,
    store_command_options,
)
from pyicloud.cli.output import console_table, print_json_text, to_json_string
from pyicloud.services.photos import (
    PhotosServiceException,
    PhotosSharedAlbumCopyError,
    PhotoSyncOptions,
)
from pyicloud.services.photos._album_selection import require_selectable_album
from pyicloud.services.photos.adoption import adopt_photo_mirror
from pyicloud.services.photos.constants import (
    legacy_shared_stream_unsupported_message,
    unsupported_shared_library_album_message,
)
from pyicloud.services.photos.recovery import (
    inspect_recovery,
    restore_photo,
    shared_cleanup,
)
from pyicloud.services.photos.sync import validate_photo_sync_options

_PHOTO_LIBRARY_KEY_HELP = "Photo library key."
_PHOTO_SHARED_STREAM_HELP = "Use shared photo stream."

app = typer.Typer(help="Browse and download iCloud Photos.")


def _parse_date_bound(value: str | None, option: str, *, end: bool) -> datetime | None:
    """Parse an ISO date or datetime; a bare ``--until`` date includes that day."""

    if value is None:
        return None
    try:
        if "T" in value or " " in value:
            return datetime.fromisoformat(value)
        day = date.fromisoformat(value)
        if end and day == date.max:
            # No later day exists, so include through the last representable instant.
            return datetime.max.replace(tzinfo=timezone.utc)
        return datetime.combine(
            day + timedelta(days=1) if end else day, datetime.min.time()
        )
    except ValueError as err:
        raise CLIAbort(
            f"{option} expects an ISO date or datetime, such as 2024-12-25."
        ) from err


def _resolve_photos_service(
    ctx: typer.Context,
    *,
    username: UsernameOption,
    session_dir: SessionDirOption,
    http_proxy: HttpProxyOption,
    https_proxy: HttpsProxyOption,
    no_verify_ssl: NoVerifySslOption,
    output_format: OutputFormatOption,
    log_level: LogLevelOption,
) -> tuple[CLIState, PyiCloudService, Any]:
    store_command_options(
        ctx,
        username=username,
        session_dir=session_dir,
        http_proxy=http_proxy,
        https_proxy=https_proxy,
        no_verify_ssl=no_verify_ssl,
        output_format=output_format,
        log_level=log_level,
    )
    state = get_state(ctx)
    api = state.get_api()
    photos = service_call("Photos", lambda: api.photos, account_name=api.account_name)
    return state, api, photos


def _resolve_photo_library(api: Any, photos: Any, library_key: str) -> Any:
    libraries = service_call(
        "Photos",
        lambda: photos.libraries,
        account_name=api.account_name,
    )
    library = libraries.get(library_key)
    if library is None:
        raise CLIAbort(f"No photo library matched '{library_key}'.")
    return library


def _resolve_cloudkit_photo_library(api: Any, photos: Any, library_key: str) -> Any:
    library = _resolve_photo_library(api, photos, library_key)
    zone_id = getattr(library, "zone_id", None)
    if getattr(library, "scope", None) == "shared-stream" or not isinstance(
        zone_id, dict
    ):
        raise CLIAbort(legacy_shared_stream_unsupported_message(library_key))
    return library


def _album_lookup_error(library: Any, library_key: str, album_name: str) -> CLIAbort:
    if getattr(library, "scope", None) == "shared-library":
        return CLIAbort(
            unsupported_shared_library_album_message(library_key, album_name)
        )
    return CLIAbort(f"No album named '{album_name}' was found.")


def _find_photo_album(container: Any, selector: str) -> Any:
    """Resolve a selectable album, preserving actionable lookup errors."""
    try:
        return require_selectable_album(container.find(selector))
    except PhotosServiceException as err:
        raise CLIAbort(str(err)) from err


def _find_library_album(library: Any, selector: str) -> Any:
    refresh = getattr(library, "refresh_albums", None)
    container = refresh() if callable(refresh) else library.albums
    return _find_photo_album(container, selector)


def _resolve_album(
    api: Any,
    photos: Any,
    *,
    album: str | None,
    library: str,
    shared_stream: bool,
) -> Any:
    """Resolve album object from either CloudKit library or shared streams.

    Args:
        api: PyiCloudService instance
        photos: Photos service instance
        album: Album name (optional for CloudKit, required for shared streams)
        library: Library key (used only for CloudKit path)
        shared_stream: Whether to use shared streams instead of CloudKit

    Returns:
        Resolved album object

    Raises:
        CLIAbort: If album resolution fails or constraints are violated
    """
    if album == "":
        raise CLIAbort("Photo album selectors cannot be empty.")
    if not shared_stream:
        library_obj = _resolve_cloudkit_photo_library(api, photos, library)
        album_obj = service_call(
            "Photos",
            lambda: (
                _find_library_album(library_obj, album) if album else library_obj.all
            ),
            account_name=api.account_name,
        )

        if album and album_obj is None:
            raise _album_lookup_error(library_obj, library, album)

    elif album:
        album_obj = service_call(
            "Photos",
            lambda: _find_photo_album(photos.shared_streams, album),
            account_name=api.account_name,
        )
        if album_obj is None:
            raise _album_lookup_error(photos.shared_streams, library, album)

    else:
        raise CLIAbort("The --shared-stream option requires an --album name.")

    return album_obj


def _build_photo_sync_options(
    *,  # noqa: S107
    directory: Path,
    state_dir: Path | None,
    library: str,
    album: list[str] | None,
    size: str | list[str] | None,
    live_photo_size: str | list[str] | None,
    folder_structure: str,
    recent: int | None,
    until_found: int | None,
    skip_videos: bool,
    skip_live_photos: bool,
    align_raw: str,
    xmp_sidecar: bool,
    set_exif_datetime: bool,
    keep_icloud_recent_days: int | None,
    only_print_filenames: bool,
    dry_run: bool,
    auto_delete: bool,
    skip_screenshots: bool = False,
    videos_only: bool = False,
    include_filename: list[str] | None = None,
    exclude_filename: list[str] | None = None,
    since: str | None = None,
    until: str | None = None,
    video_directory: str = "",
    screenshot_directory: str = "",
    live_photo_directory: str = "",
    xmp_only: bool = False,
    resume: bool = False,
    strict_size: bool = False,
    skip_live_photo_videos: bool = False,
) -> PhotoSyncOptions:
    """Build one canonical sync options object for sync-style commands."""

    sizes = (
        [size] if isinstance(size, str) else list(dict.fromkeys(size or ["original"]))
    )
    motion = (
        [live_photo_size]
        if isinstance(live_photo_size, str)
        else list(dict.fromkeys(live_photo_size or ["original"]))
    )
    return PhotoSyncOptions(
        directory=directory,
        state_dir=state_dir,
        library=library,
        albums=tuple(album or ()),
        size=sizes[0] if len(sizes) == 1 else "original",
        live_photo_size=motion[0] if len(motion) == 1 else "original",
        sizes=tuple(sizes) if len(sizes) > 1 else (),
        live_photo_sizes=tuple(motion) if len(motion) > 1 else (),
        strict_size=strict_size,
        skip_live_photo_videos=skip_live_photo_videos,
        folder_structure=folder_structure,
        recent=recent,
        until_found=until_found,
        skip_videos=skip_videos,
        skip_live_photos=skip_live_photos,
        align_raw=align_raw,
        xmp_sidecar=xmp_sidecar,
        set_exif_datetime=set_exif_datetime,
        keep_icloud_recent_days=keep_icloud_recent_days,
        only_print_filenames=only_print_filenames,
        dry_run=dry_run,
        auto_delete=auto_delete,
        skip_screenshots=skip_screenshots,
        videos_only=videos_only,
        include_filename=tuple(include_filename or ()),
        exclude_filename=tuple(exclude_filename or ()),
        since=_parse_date_bound(since, "--since", end=False),
        until=_parse_date_bound(until, "--until", end=True),
        video_directory=video_directory,
        screenshot_directory=screenshot_directory,
        live_photo_directory=live_photo_directory,
        xmp_only=xmp_only,
        resume=resume,
    )


def _render_photo_sync_result(
    state: Any, payload: dict[str, Any], *, title: str
) -> None:
    """Render one photo sync result in text mode."""

    state.console.print(
        console_table(
            title,
            ["Metric", "Value"],
            [
                ("Directory", payload["directory"]),
                ("State Path", payload["state_path"]),
                ("Library", payload["library"]),
                ("Albums", ", ".join(payload["albums"]) or "(all photos)"),
                ("Album IDs", ", ".join(payload.get("album_ids", []))),
                ("Sync Cursor", payload["sync_cursor"] or ""),
                ("Short Circuited", payload["short_circuited"]),
                ("Complete", payload.get("complete", True)),
                ("Completion Reason", payload.get("completion_reason") or ""),
                ("Failed", payload.get("failed_count", 0)),
                ("Downloaded", payload["downloaded_count"]),
                ("Skipped", payload["skipped_count"]),
                ("Deleted", payload["deleted_count"]),
                ("Listed", payload["listed_count"]),
                ("Exported", payload.get("exported_count", 0)),
            ],
        )
    )
    for item in payload["items"]:
        requested = item.get("requested_keys", [])
        mismatch = requested and requested != [item.get("resource_key")]
        if (
            item["action"] == "skipped"
            and item.get("reason") == "already-current"
            and not mismatch
        ):
            continue
        description = f"{item['action']}: {item['path']}"
        if item["action"] in {"would-delete", "deleted", "skipped", "failed"}:
            scope = "remote" if item["resource_key"] == "remote" else "local"
            description += f" ({scope}, {item.get('reason') or 'unspecified'})"
        if mismatch:
            description += (
                f" (requested: {', '.join(requested)}, actual: {item['resource_key']})"
            )
        state.console.print(description)


def _iter_photo_watch_results(
    *,
    api: Any,
    photos: Any,
    options: PhotoSyncOptions,
    interval_seconds: int,
    iterations: int | None,
) -> Iterator[dict[str, Any]]:
    """Yield normalized sync payloads from the watch iterator."""

    watch_iter = service_call(
        "Photos",
        lambda: photos.watch(
            options,
            interval_seconds=interval_seconds,
            iterations=iterations,
        ),
        account_name=api.account_name,
    )
    run_number = 0
    while True:
        try:
            sync_result = service_call(
                "Photos",
                lambda: next(watch_iter),
                account_name=api.account_name,
            )
        except StopIteration:
            return
        run_number += 1
        payload = normalize_photo_sync_result(sync_result)
        payload["iteration"] = run_number
        yield payload


def _print_photo_watch_start(
    state: Any,
    *,
    iteration: int,
    interval_seconds: int,
    iterations: int | None,
) -> None:
    """Print a lightweight progress message before one watch iteration starts."""

    if iterations is None:
        state.console.print(
            f"Starting photo watch run {iteration} "
            f"(poll interval {interval_seconds}s)..."
        )
        return
    state.console.print(
        "Starting photo watch run "
        f"{iteration} of {iterations} (poll interval {interval_seconds}s)..."
    )


def _print_photo_watch_wait(
    state: Any,
    *,
    interval_seconds: int,
    next_iteration: int,
    iterations: int | None,
) -> None:
    """Print a progress message between completed watch iterations."""

    if iterations is None:
        state.console.print(
            f"Waiting {interval_seconds}s before photo watch run {next_iteration}..."
        )
        return
    state.console.print(
        "Waiting "
        f"{interval_seconds}s before photo watch run {next_iteration} "
        f"of {iterations}..."
    )


@app.command("albums")
def photos_albums(
    ctx: typer.Context,
    username: UsernameOption = None,
    session_dir: SessionDirOption = None,
    http_proxy: HttpProxyOption = None,
    https_proxy: HttpsProxyOption = None,
    no_verify_ssl: NoVerifySslOption = False,
    output_format: OutputFormatOption = DEFAULT_OUTPUT_FORMAT,
    log_level: LogLevelOption = DEFAULT_LOG_LEVEL,
) -> None:
    """List photo albums."""
    state, api, photos = _resolve_photos_service(
        ctx,
        username=username,
        session_dir=session_dir,
        http_proxy=http_proxy,
        https_proxy=https_proxy,
        no_verify_ssl=no_verify_ssl,
        output_format=output_format,
        log_level=log_level,
    )
    payload = [
        normalize_album(album)
        for album in service_call(
            "Photos",
            lambda: list(photos.albums),
            account_name=api.account_name,
        )
    ]
    if state.json_output:
        state.write_json(payload)
        return
    state.console.print(
        console_table(
            "Photo Albums",
            ["ID", "Name", "Full Name", "Type", "Count"],
            [
                (
                    album["id"],
                    album["name"],
                    album["full_name"],
                    "Folder" if album["is_folder"] else "Album",
                    album["count"],
                )
                for album in payload
            ],
        )
    )


@app.command("shared-streams")
def photos_shared_streams(
    ctx: typer.Context,
    username: UsernameOption = None,
    session_dir: SessionDirOption = None,
    http_proxy: HttpProxyOption = None,
    https_proxy: HttpsProxyOption = None,
    no_verify_ssl: NoVerifySslOption = False,
    output_format: OutputFormatOption = DEFAULT_OUTPUT_FORMAT,
    log_level: LogLevelOption = DEFAULT_LOG_LEVEL,
) -> None:
    """List shared photo streams."""
    state, api, photos = _resolve_photos_service(
        ctx,
        username=username,
        session_dir=session_dir,
        http_proxy=http_proxy,
        https_proxy=https_proxy,
        no_verify_ssl=no_verify_ssl,
        output_format=output_format,
        log_level=log_level,
    )
    payload = [
        normalize_album(album)
        for album in service_call(
            "Photos",
            lambda: list(photos.shared_streams),
            account_name=api.account_name,
        )
    ]
    if state.json_output:
        state.write_json(payload)
        return
    state.console.print(
        console_table(
            "Shared Photo Streams",
            ["ID", "Name", "Full Name", "Type", "Count"],
            [
                (
                    album["id"],
                    album["name"],
                    album["full_name"],
                    "Folder" if album["is_folder"] else "Album",
                    album["count"],
                )
                for album in payload
            ],
        )
    )


@app.command("libraries")
def photos_libraries(
    ctx: typer.Context,
    username: UsernameOption = None,
    session_dir: SessionDirOption = None,
    http_proxy: HttpProxyOption = None,
    https_proxy: HttpsProxyOption = None,
    no_verify_ssl: NoVerifySslOption = False,
    output_format: OutputFormatOption = DEFAULT_OUTPUT_FORMAT,
    log_level: LogLevelOption = DEFAULT_LOG_LEVEL,
) -> None:
    """List available photo libraries and sync cursors."""
    state, api, photos = _resolve_photos_service(
        ctx,
        username=username,
        session_dir=session_dir,
        http_proxy=http_proxy,
        https_proxy=https_proxy,
        no_verify_ssl=no_verify_ssl,
        output_format=output_format,
        log_level=log_level,
    )
    payload = [
        normalize_photo_library(key, library)
        for key, library in service_call(
            "Photos",
            photos.libraries.items,
            account_name=api.account_name,
        )
    ]
    if state.json_output:
        state.write_json(payload)
        return
    state.console.print(
        console_table(
            "Photo Libraries",
            ["Key", "Scope", "Zone", "Indexing", "Sync Cursor"],
            [
                (
                    item["key"],
                    item["scope"],
                    item["zone_name"],
                    item["indexing_state"],
                    item["sync_cursor"],
                )
                for item in payload
            ],
        )
    )


@app.command("list")
def photos_list(
    ctx: typer.Context,  # noqa: S107
    album: str | None = typer.Option(
        None,
        "--album",
        help="Album ID, full path or unique name. Defaults to all photos.",
    ),
    library: str = typer.Option("root", "--library", help=_PHOTO_LIBRARY_KEY_HELP),
    shared_stream: bool = typer.Option(
        False, "--shared-stream", help=_PHOTO_SHARED_STREAM_HELP
    ),
    limit: int = typer.Option(50, "--limit", min=1, help="Maximum photos to show."),
    since: str | None = typer.Option(
        None,
        "--since",
        help="Only photos captured on or after this ISO date or datetime.",
    ),
    until: str | None = typer.Option(
        None,
        "--until",
        help=(
            "Only photos captured before this ISO datetime, or on or before "
            "this ISO date."
        ),
    ),
    username: UsernameOption = None,
    session_dir: SessionDirOption = None,
    http_proxy: HttpProxyOption = None,
    https_proxy: HttpsProxyOption = None,
    no_verify_ssl: NoVerifySslOption = False,
    output_format: OutputFormatOption = DEFAULT_OUTPUT_FORMAT,
    log_level: LogLevelOption = DEFAULT_LOG_LEVEL,
) -> None:
    """List photo assets, optionally within a capture-date range."""
    start = _parse_date_bound(since, "--since", end=False)
    end = _parse_date_bound(until, "--until", end=True)
    state, api, photos = _resolve_photos_service(
        ctx,
        username=username,
        session_dir=session_dir,
        http_proxy=http_proxy,
        https_proxy=https_proxy,
        no_verify_ssl=no_verify_ssl,
        output_format=output_format,
        log_level=log_level,
    )

    album_obj = _resolve_album(
        api,
        photos,
        album=album,
        library=library,
        shared_stream=shared_stream,
    )

    payload = [
        normalize_photo(item)
        for item in service_call(
            "Photos",
            lambda: list(
                islice(
                    album_obj.photos_between(start, end)
                    if start is not None or end is not None
                    else album_obj.photos,
                    limit,
                )
            ),
            account_name=api.account_name,
        )
    ]
    if state.json_output:
        state.write_json(payload)
        return

    state.console.print(
        console_table(
            "Photos",
            ["ID", "Filename", "Type", "Created", "Size"]
            + (["Liked", "Like Count"] if shared_stream else []),
            [
                (
                    photo["id"],
                    photo["filename"],
                    photo["item_type"],
                    photo["created"],
                    photo["size"],
                )
                + ((photo["liked"], photo["like_count"]) if shared_stream else ())
                for photo in payload
            ],
        )
    )


def _photo_by_id(library: Any, photo_id: str) -> Any:
    return library.all[photo_id]


def _resolve_shared_album(api: Any, photos: Any, title: str) -> Any:
    libraries = service_call(
        "Photos",
        lambda: list(photos.libraries.values()),
        account_name=api.account_name,
    )
    for library in libraries:
        if getattr(library, "scope", None) != "shared-album":
            continue
        library_title = service_call(
            "Photos",
            partial(getattr, library, "title"),
            account_name=api.account_name,
        )
        if library_title == title:
            return library
    raise CLIAbort(f"No shared album named '{title}' was found.")


@app.command("add-to-shared-album")
def photos_add_to_shared_album(
    ctx: typer.Context,
    photo_ids: list[str] = typer.Argument(..., help="Photo asset ids to add."),
    shared_album: str = typer.Option(
        ..., "--shared-album", help="Title of the shared album to add the photos to."
    ),
    library: str = typer.Option(
        "root", "--library", help="Library key the photos come from."
    ),
    batch_id: str | None = typer.Option(
        None,
        "--batch-id",
        help="Retry a partially applied batch id from a previous error.",
    ),
    username: UsernameOption = None,
    session_dir: SessionDirOption = None,
    http_proxy: HttpProxyOption = None,
    https_proxy: HttpsProxyOption = None,
    no_verify_ssl: NoVerifySslOption = False,
    output_format: OutputFormatOption = DEFAULT_OUTPUT_FORMAT,
    log_level: LogLevelOption = DEFAULT_LOG_LEVEL,
) -> None:
    """Add photos already in iCloud Photos to a shared album."""
    state, api, photos = _resolve_photos_service(
        ctx,
        username=username,
        session_dir=session_dir,
        http_proxy=http_proxy,
        https_proxy=https_proxy,
        no_verify_ssl=no_verify_ssl,
        output_format=output_format,
        log_level=log_level,
    )
    source = _resolve_cloudkit_photo_library(api, photos, library)
    target = _resolve_shared_album(api, photos, shared_album)
    selected = []
    for photo_id in photo_ids:
        try:
            selected.append(
                service_call(
                    "Photos",
                    partial(_photo_by_id, source, photo_id),
                    account_name=api.account_name,
                )
            )
        except KeyError as err:
            raise CLIAbort(f"No photo matched '{photo_id}'.") from err
    try:
        statuses = service_call(
            "Photos",
            lambda: target.add_photos(selected, batch_id=batch_id),
            account_name=api.account_name,
        )
    except PhotosSharedAlbumCopyError as err:
        detail = (
            f"{err} ({len(err.copied)} photo(s) already in the album; "
            f"retry with --batch-id {err.batch_id})"
        )
        raise CLIAbort(detail) from err
    except PhotosServiceException as err:
        raise CLIAbort(str(err)) from err
    payload = {
        "shared_album": shared_album,
        "photo_ids": [photo.id for photo in selected],
        "jobs": [status.model_dump(mode="json") for status in statuses],
    }
    if state.json_output:
        state.write_json(payload)
        return
    state.console.print(
        f"Added {len(selected)} photo(s) to shared album '{shared_album}'."
    )


@app.command("get")
def photos_get(
    ctx: typer.Context,
    photo_id: str = typer.Argument(..., help="Photo asset id."),
    album: str | None = typer.Option(
        None,
        "--album",
        help="Album ID, full path or unique name to search.",
    ),
    shared_stream: bool = typer.Option(
        False, "--shared-stream", help=_PHOTO_SHARED_STREAM_HELP
    ),
    library: str = typer.Option("root", "--library", help=_PHOTO_LIBRARY_KEY_HELP),
    username: UsernameOption = None,
    session_dir: SessionDirOption = None,
    http_proxy: HttpProxyOption = None,
    https_proxy: HttpsProxyOption = None,
    no_verify_ssl: NoVerifySslOption = False,
    output_format: OutputFormatOption = DEFAULT_OUTPUT_FORMAT,
    log_level: LogLevelOption = DEFAULT_LOG_LEVEL,
) -> None:
    """Show detailed metadata for a single photo asset."""
    state, api, photos = _resolve_photos_service(
        ctx,
        username=username,
        session_dir=session_dir,
        http_proxy=http_proxy,
        https_proxy=https_proxy,
        no_verify_ssl=no_verify_ssl,
        output_format=output_format,
        log_level=log_level,
    )

    album_obj = _resolve_album(
        api,
        photos,
        album=album,
        library=library,
        shared_stream=shared_stream,
    )

    try:
        photo = service_call(
            "Photos",
            lambda: (album_obj if album_obj is not None else photos.all)[photo_id],
            account_name=api.account_name,
        )
    except KeyError as err:
        raise CLIAbort(f"No photo matched '{photo_id}'.") from err
    payload = normalize_photo_details(photo)
    if state.json_output:
        state.write_json(payload)
        return
    print_json_text(state.console, payload)


@app.command("changes")
def photos_changes(
    ctx: typer.Context,
    library: str = typer.Option("root", "--library", help=_PHOTO_LIBRARY_KEY_HELP),
    since: str | None = typer.Option(
        None, "--since", help="Sync cursor to fetch changes after."
    ),
    limit: int = typer.Option(100, "--limit", min=1, help="Maximum changes to show."),
    username: UsernameOption = None,
    session_dir: SessionDirOption = None,
    http_proxy: HttpProxyOption = None,
    https_proxy: HttpsProxyOption = None,
    no_verify_ssl: NoVerifySslOption = False,
    output_format: OutputFormatOption = DEFAULT_OUTPUT_FORMAT,
    log_level: LogLevelOption = DEFAULT_LOG_LEVEL,
) -> None:
    """List incremental photo change events."""
    state, api, photos = _resolve_photos_service(
        ctx,
        username=username,
        session_dir=session_dir,
        http_proxy=http_proxy,
        https_proxy=https_proxy,
        no_verify_ssl=no_verify_ssl,
        output_format=output_format,
        log_level=log_level,
    )
    library_obj = _resolve_cloudkit_photo_library(api, photos, library)
    payload = [
        normalize_photo_change(change)
        for change in service_call(
            "Photos",
            lambda: list(islice(library_obj.iter_changes(since=since), limit)),
            account_name=api.account_name,
        )
    ]
    if state.json_output:
        state.write_json(payload)
        return
    state.console.print(
        console_table(
            "Photo Changes",
            ["Kind", "Record", "Type", "Deleted", "Modified"],
            [
                (
                    item["kind"],
                    item["record_name"],
                    item["record_type"],
                    item["deleted"],
                    item["modified"],
                )
                for item in payload
            ],
        )
    )


@app.command("sync-cursor")
def photos_sync_cursor(
    ctx: typer.Context,
    library: str = typer.Option("root", "--library", help=_PHOTO_LIBRARY_KEY_HELP),
    username: UsernameOption = None,
    session_dir: SessionDirOption = None,
    http_proxy: HttpProxyOption = None,
    https_proxy: HttpsProxyOption = None,
    no_verify_ssl: NoVerifySslOption = False,
    output_format: OutputFormatOption = DEFAULT_OUTPUT_FORMAT,
    log_level: LogLevelOption = DEFAULT_LOG_LEVEL,
) -> None:
    """Show the current sync cursor for a photo library."""
    state, api, photos = _resolve_photos_service(
        ctx,
        username=username,
        session_dir=session_dir,
        http_proxy=http_proxy,
        https_proxy=https_proxy,
        no_verify_ssl=no_verify_ssl,
        output_format=output_format,
        log_level=log_level,
    )
    library_obj = _resolve_cloudkit_photo_library(api, photos, library)
    if not hasattr(library_obj, "sync_cursor"):
        raise CLIAbort(f"Photo library '{library}' does not support sync cursors.")
    cursor = service_call(
        "Photos",
        library_obj.sync_cursor,
        account_name=api.account_name,
    )
    payload = normalize_sync_cursor(cursor, library=library)
    if state.json_output:
        state.write_json(payload)
        return
    state.console.print(cursor)


@app.command("download")
def photos_download(
    ctx: typer.Context,  # noqa: S107
    photo_id: str = typer.Argument(..., help="Photo asset id."),
    album: str | None = typer.Option(
        None,
        "--album",
        help="Album ID, full path or unique name to search.",
    ),
    shared_stream: bool = typer.Option(
        False, "--shared-stream", help=_PHOTO_SHARED_STREAM_HELP
    ),
    library: str = typer.Option("root", "--library", help=_PHOTO_LIBRARY_KEY_HELP),
    output: Path = typer.Option(..., "--output", help="Destination file path."),
    version: str = typer.Option(
        "original",
        "--version",
        help="Photo version, including adjusted or adjusted_video.",
    ),
    username: UsernameOption = None,
    session_dir: SessionDirOption = None,
    http_proxy: HttpProxyOption = None,
    https_proxy: HttpsProxyOption = None,
    no_verify_ssl: NoVerifySslOption = False,
    output_format: OutputFormatOption = DEFAULT_OUTPUT_FORMAT,
    log_level: LogLevelOption = DEFAULT_LOG_LEVEL,
) -> None:
    """Download a photo asset."""
    state, api, photos = _resolve_photos_service(
        ctx,
        username=username,
        session_dir=session_dir,
        http_proxy=http_proxy,
        https_proxy=https_proxy,
        no_verify_ssl=no_verify_ssl,
        output_format=output_format,
        log_level=log_level,
    )

    album_obj = _resolve_album(
        api,
        photos,
        album=album,
        library=library,
        shared_stream=shared_stream,
    )

    try:
        photo = service_call(
            "Photos",
            lambda: (album_obj if album_obj is not None else photos.all)[photo_id],
            account_name=api.account_name,
        )
    except KeyError as err:
        raise CLIAbort(f"No photo matched '{photo_id}'.") from err

    data = service_call(
        "Photos",
        lambda: photo.download(version=version),
        account_name=api.account_name,
    )
    if data is None:
        raise CLIAbort("No data was returned for that photo version.")
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_bytes(data)
    if state.json_output:
        state.write_json({
            "photo_id": photo_id,
            "path": str(output),
            "version": version,
        })
        return
    state.console.print(str(output))


@app.command("sync")
def photos_sync(
    ctx: typer.Context,  # noqa: S107
    directory: Path = typer.Option(
        ...,
        "--directory",
        file_okay=False,
        dir_okay=True,
        resolve_path=True,
        help="Destination directory for synced photos.",
    ),
    album: list[str] | None = typer.Option(
        None,
        "--album",
        help="Album ID, full path or unique name. Repeat to sync multiple albums.",
    ),
    library: str = typer.Option("root", "--library", help=_PHOTO_LIBRARY_KEY_HELP),
    state_dir: Path | None = typer.Option(
        None,
        "--state-dir",
        file_okay=False,
        dir_okay=True,
        resolve_path=True,
        help=(
            "Directory for persistent sync state. Defaults to "
            "<directory>/.pyicloud-state."
        ),
    ),
    size: list[str] | None = typer.Option(
        None,
        "--size",
        help=(
            "Repeat for multiple sizes: original, alternative, medium, "
            "thumb, adjusted, both."
        ),
    ),
    live_photo_size: list[str] | None = typer.Option(
        None,
        "--live-photo-size",
        help="Repeat for multiple Live Photo video sizes: original, medium, thumb.",
    ),
    strict_size: bool = typer.Option(
        False,
        "--strict-size",
        help="Fail unavailable renditions instead of falling back.",
    ),
    skip_live_photo_videos: bool = typer.Option(
        False,
        "--skip-live-photo-videos",
        help="Keep stills but omit their companion videos.",
    ),
    folder_structure: str = typer.Option(
        "none",
        "--folder-structure",
        help=(
            "Datetime folder layout, for example '{:%Y/%m}', or "
            "'none' for a flat directory."
        ),
    ),
    recent: int | None = typer.Option(
        None,
        "--recent",
        min=1,
        help="Only sync photos added within the last N days.",
    ),
    until_found: int | None = typer.Option(
        None,
        "--until-found",
        min=1,
        help="Stop after N consecutive assets with all requested files current.",
    ),
    skip_videos: bool = typer.Option(
        False,
        "--skip-videos",
        help="Skip standalone videos and live photo video companions.",
    ),
    skip_live_photos: bool = typer.Option(
        False,
        "--skip-live-photos",
        help="Skip live photo assets entirely.",
    ),
    align_raw: str = typer.Option(
        "as-is",
        "--align-raw",
        help="Treat RAW+JPEG pairs as: as-is, original, or alternative.",
    ),
    xmp_sidecar: bool = typer.Option(
        False,
        "--xmp-sidecar",
        help=(
            "Export generated XMP sidecars next to synced primary photo files "
            "without replacing existing sidecars."
        ),
    ),
    set_exif_datetime: bool = typer.Option(
        False,
        "--set-exif-datetime",
        help=(
            "Set JPEG EXIF created timestamps when the file does not already have them."
        ),
    ),
    keep_icloud_recent_days: int | None = typer.Option(
        None,
        "--keep-icloud-recent-days",
        min=0,
        help=(
            "Delete remote assets after verified original downloads unless they "
            "were taken within N days."
        ),
    ),
    only_print_filenames: bool = typer.Option(
        False,
        "--only-print-filenames",
        help="Print the target filenames without downloading them.",
    ),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help="Preview sync actions without writing files or state.",
    ),
    skip_screenshots: bool = typer.Option(
        False, "--skip-screenshots", help="Exclude screenshots."
    ),
    videos_only: bool = typer.Option(
        False, "--videos-only", help="Select standalone movies only."
    ),
    include_filename: list[str] | None = typer.Option(
        None, "--include-filename", help="Include original filename glob (repeatable)."
    ),
    exclude_filename: list[str] | None = typer.Option(
        None, "--exclude-filename", help="Exclude original filename glob (repeatable)."
    ),
    since: str | None = typer.Option(
        None, "--since", help="Capture date or time, inclusive."
    ),
    until: str | None = typer.Option(
        None, "--until", help="Inclusive capture date or exclusive time."
    ),
    video_directory: str = typer.Option(
        "", "--video-directory", help="Movie subdirectory."
    ),
    screenshot_directory: str = typer.Option(
        "", "--screenshot-directory", help="Screenshot subdirectory."
    ),
    live_photo_directory: str = typer.Option(
        "", "--live-photo-directory", help="Live Photo video subdirectory."
    ),
    xmp_only: bool = typer.Option(
        False, "--xmp-only", help="Export only XMP metadata without downloading media."
    ),
    resume: bool = typer.Option(
        False, "--resume", help="Keep verified partial Photos downloads for retry."
    ),
    auto_delete: bool = typer.Option(
        False,
        "--auto-delete",
        help=(
            "Delete verified, unprotected local files confirmed removed remotely for "
            "this sync target."
        ),
    ),
    username: UsernameOption = None,
    session_dir: SessionDirOption = None,
    http_proxy: HttpProxyOption = None,
    https_proxy: HttpsProxyOption = None,
    no_verify_ssl: NoVerifySslOption = False,
    output_format: OutputFormatOption = DEFAULT_OUTPUT_FORMAT,
    log_level: LogLevelOption = DEFAULT_LOG_LEVEL,
) -> None:
    """Synchronize photo resources into a local directory."""
    options = _build_photo_sync_options(
        directory=directory,
        state_dir=state_dir,
        library=library,
        album=album,
        size=size,
        live_photo_size=live_photo_size,
        strict_size=strict_size,
        skip_live_photo_videos=skip_live_photo_videos,
        folder_structure=folder_structure,
        recent=recent,
        until_found=until_found,
        skip_videos=skip_videos,
        skip_live_photos=skip_live_photos,
        align_raw=align_raw,
        xmp_sidecar=xmp_sidecar,
        set_exif_datetime=set_exif_datetime,
        keep_icloud_recent_days=keep_icloud_recent_days,
        only_print_filenames=only_print_filenames,
        dry_run=dry_run,
        auto_delete=auto_delete,
        skip_screenshots=skip_screenshots,
        videos_only=videos_only,
        include_filename=include_filename,
        exclude_filename=exclude_filename,
        since=since,
        until=until,
        video_directory=video_directory,
        screenshot_directory=screenshot_directory,
        live_photo_directory=live_photo_directory,
        xmp_only=xmp_only,
        resume=resume,
    )
    try:
        validate_photo_sync_options(options)
    except PhotosServiceException as err:
        raise CLIAbort(str(err)) from err
    state, api, photos = _resolve_photos_service(
        ctx,
        username=username,
        session_dir=session_dir,
        http_proxy=http_proxy,
        https_proxy=https_proxy,
        no_verify_ssl=no_verify_ssl,
        output_format=output_format,
        log_level=log_level,
    )
    try:
        sync_result = service_call(
            "Photos",
            partial(photos.sync, options),
            account_name=api.account_name,
        )
    except PhotosServiceException as err:
        raise CLIAbort(str(err)) from err
    payload = normalize_photo_sync_result(sync_result)
    if state.json_output:
        state.write_json(payload)
    elif only_print_filenames:
        for item in payload["items"]:
            if item.get("reason") != "rendition-unavailable":
                state.console.print(item["path"])
    else:
        _render_photo_sync_result(state, payload, title="Photo Sync")
    if payload["failed_count"]:
        raise typer.Exit(code=1)


@app.command("watch")
def photos_watch(  # noqa: S3776
    ctx: typer.Context,  # noqa: S107
    directory: Path = typer.Option(
        ...,
        "--directory",
        file_okay=False,
        dir_okay=True,
        resolve_path=True,
        help="Destination directory for synced photos.",
    ),
    album: list[str] | None = typer.Option(
        None,
        "--album",
        help="Album ID, full path or unique name. Repeat to sync multiple albums.",
    ),
    library: str = typer.Option("root", "--library", help=_PHOTO_LIBRARY_KEY_HELP),
    state_dir: Path | None = typer.Option(
        None,
        "--state-dir",
        file_okay=False,
        dir_okay=True,
        resolve_path=True,
        help=(
            "Directory for persistent sync state. Defaults to "
            "<directory>/.pyicloud-state."
        ),
    ),
    size: list[str] | None = typer.Option(
        None,
        "--size",
        help=(
            "Repeat for multiple sizes: original, alternative, medium, "
            "thumb, adjusted, both."
        ),
    ),
    live_photo_size: list[str] | None = typer.Option(
        None,
        "--live-photo-size",
        help="Repeat for multiple Live Photo video sizes: original, medium, thumb.",
    ),
    strict_size: bool = typer.Option(
        False,
        "--strict-size",
        help="Fail unavailable renditions instead of falling back.",
    ),
    skip_live_photo_videos: bool = typer.Option(
        False,
        "--skip-live-photo-videos",
        help="Keep stills but omit their companion videos.",
    ),
    folder_structure: str = typer.Option(
        "none",
        "--folder-structure",
        help=(
            "Datetime folder layout, for example '{:%Y/%m}', or "
            "'none' for a flat directory."
        ),
    ),
    recent: int | None = typer.Option(
        None,
        "--recent",
        min=1,
        help="Only sync photos added within the last N days.",
    ),
    until_found: int | None = typer.Option(
        None,
        "--until-found",
        min=1,
        help="Stop after N consecutive assets with all requested files current.",
    ),
    skip_videos: bool = typer.Option(
        False,
        "--skip-videos",
        help="Skip standalone videos and live photo video companions.",
    ),
    skip_live_photos: bool = typer.Option(
        False,
        "--skip-live-photos",
        help="Skip live photo assets entirely.",
    ),
    align_raw: str = typer.Option(
        "as-is",
        "--align-raw",
        help="Treat RAW+JPEG pairs as: as-is, original, or alternative.",
    ),
    xmp_sidecar: bool = typer.Option(
        False,
        "--xmp-sidecar",
        help=(
            "Export generated XMP sidecars next to synced primary photo files "
            "without replacing existing sidecars."
        ),
    ),
    set_exif_datetime: bool = typer.Option(
        False,
        "--set-exif-datetime",
        help=(
            "Set JPEG EXIF created timestamps when the file does not already have them."
        ),
    ),
    keep_icloud_recent_days: int | None = typer.Option(
        None,
        "--keep-icloud-recent-days",
        min=0,
        help=(
            "Delete remote assets after verified original downloads unless they "
            "were taken within N days."
        ),
    ),
    only_print_filenames: bool = typer.Option(
        False,
        "--only-print-filenames",
        help="Print the target filenames without downloading them.",
    ),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help="Preview sync actions without writing files or state.",
    ),
    skip_screenshots: bool = typer.Option(
        False, "--skip-screenshots", help="Exclude screenshots."
    ),
    videos_only: bool = typer.Option(
        False, "--videos-only", help="Select standalone movies only."
    ),
    include_filename: list[str] | None = typer.Option(
        None, "--include-filename", help="Include original filename glob (repeatable)."
    ),
    exclude_filename: list[str] | None = typer.Option(
        None, "--exclude-filename", help="Exclude original filename glob (repeatable)."
    ),
    since: str | None = typer.Option(
        None, "--since", help="Capture date or time, inclusive."
    ),
    until: str | None = typer.Option(
        None, "--until", help="Inclusive capture date or exclusive time."
    ),
    video_directory: str = typer.Option(
        "", "--video-directory", help="Movie subdirectory."
    ),
    screenshot_directory: str = typer.Option(
        "", "--screenshot-directory", help="Screenshot subdirectory."
    ),
    live_photo_directory: str = typer.Option(
        "", "--live-photo-directory", help="Live Photo video subdirectory."
    ),
    xmp_only: bool = typer.Option(
        False, "--xmp-only", help="Export only XMP metadata without downloading media."
    ),
    resume: bool = typer.Option(
        False, "--resume", help="Keep verified partial Photos downloads for retry."
    ),
    auto_delete: bool = typer.Option(
        False,
        "--auto-delete",
        help=(
            "Delete verified, unprotected local files confirmed removed remotely for "
            "this sync target."
        ),
    ),
    interval: int = typer.Option(
        300,
        "--interval",
        min=1,
        help="Poll interval in seconds between sync runs.",
    ),
    iterations: int | None = typer.Option(
        None,
        "--iterations",
        min=1,
        help="Stop after N sync runs. Defaults to watching until interrupted.",
    ),
    username: UsernameOption = None,
    session_dir: SessionDirOption = None,
    http_proxy: HttpProxyOption = None,
    https_proxy: HttpsProxyOption = None,
    no_verify_ssl: NoVerifySslOption = False,
    output_format: OutputFormatOption = DEFAULT_OUTPUT_FORMAT,
    log_level: LogLevelOption = DEFAULT_LOG_LEVEL,
) -> None:
    """Watch a photo sync target and rerun it on a fixed interval."""

    options = _build_photo_sync_options(
        directory=directory,
        state_dir=state_dir,
        library=library,
        album=album,
        size=size,
        live_photo_size=live_photo_size,
        strict_size=strict_size,
        skip_live_photo_videos=skip_live_photo_videos,
        folder_structure=folder_structure,
        recent=recent,
        until_found=until_found,
        skip_videos=skip_videos,
        skip_live_photos=skip_live_photos,
        align_raw=align_raw,
        xmp_sidecar=xmp_sidecar,
        set_exif_datetime=set_exif_datetime,
        keep_icloud_recent_days=keep_icloud_recent_days,
        only_print_filenames=only_print_filenames,
        dry_run=dry_run,
        auto_delete=auto_delete,
        skip_screenshots=skip_screenshots,
        videos_only=videos_only,
        include_filename=include_filename,
        exclude_filename=exclude_filename,
        since=since,
        until=until,
        video_directory=video_directory,
        screenshot_directory=screenshot_directory,
        live_photo_directory=live_photo_directory,
        xmp_only=xmp_only,
        resume=resume,
    )
    try:
        validate_photo_sync_options(options)
    except PhotosServiceException as err:
        raise CLIAbort(str(err)) from err
    state, api, photos = _resolve_photos_service(
        ctx,
        username=username,
        session_dir=session_dir,
        http_proxy=http_proxy,
        https_proxy=https_proxy,
        no_verify_ssl=no_verify_ssl,
        output_format=output_format,
        log_level=log_level,
    )
    try:
        if state.json_output:
            if iterations is None:
                for payload in _iter_photo_watch_results(
                    api=api,
                    photos=photos,
                    options=options,
                    interval_seconds=interval,
                    iterations=iterations,
                ):
                    state.console.print(to_json_string(payload))
                    if payload["completion_reason"] == "remote-deletion-uncertain":
                        raise typer.Exit(code=1)
                return
            payloads = list(
                _iter_photo_watch_results(
                    api=api,
                    photos=photos,
                    options=options,
                    interval_seconds=interval,
                    iterations=iterations,
                )
            )
            state.write_json(payloads)
            if any(payload["failed_count"] for payload in payloads):
                raise typer.Exit(code=1)
            return

        completed_iterations = 0
        had_failures = False
        while iterations is None or completed_iterations < iterations:
            next_iteration = completed_iterations + 1
            if completed_iterations > 0:
                _print_photo_watch_wait(
                    state,
                    interval_seconds=interval,
                    next_iteration=next_iteration,
                    iterations=iterations,
                )
                time.sleep(interval)
                state.console.print()
            _print_photo_watch_start(
                state,
                iteration=next_iteration,
                interval_seconds=interval,
                iterations=iterations,
            )
            sync_result = service_call(
                "Photos",
                partial(photos.sync, options),
                account_name=api.account_name,
            )
            completed_iterations += 1
            payload = normalize_photo_sync_result(sync_result)
            options = options.pin_watch_albums(
                payload["album_ids"], payload["state_path"]
            )
            payload["iteration"] = completed_iterations
            had_failures |= bool(payload["failed_count"])
            if only_print_filenames:
                if iterations is None or (iterations and iterations > 1):
                    state.console.print(f"run {payload['iteration']}")
                for item in payload["items"]:
                    if item.get("reason") != "rendition-unavailable":
                        state.console.print(item["path"])
            else:
                _render_photo_sync_result(
                    state,
                    payload,
                    title=f"Photo Watch Run {payload['iteration']}",
                )
            if payload["completion_reason"] == "remote-deletion-uncertain":
                break
        if had_failures:
            raise typer.Exit(code=1)
    except PhotosServiceException as err:
        raise CLIAbort(str(err)) from err
    except KeyboardInterrupt as err:
        raise typer.Exit(code=130) from err


@app.command("adopt")
def photos_adopt(
    ctx: typer.Context,
    directory: Path = typer.Option(
        ..., "--directory", exists=True, file_okay=False, resolve_path=True
    ),
    library: str = typer.Option("root", "--library"),
    folder_structure: str = typer.Option("none", "--folder-structure"),
    apply: bool = typer.Option(
        False, "--apply", help="Record verified files as protected mirror entries."
    ),
    username: UsernameOption = None,
    session_dir: SessionDirOption = None,
    http_proxy: HttpProxyOption = None,
    https_proxy: HttpsProxyOption = None,
    no_verify_ssl: NoVerifySslOption = False,
    output_format: OutputFormatOption = DEFAULT_OUTPUT_FORMAT,
    log_level: LogLevelOption = DEFAULT_LOG_LEVEL,
) -> None:
    """Verify existing mirror files against iCloud without modifying media."""
    state, api, photos = _resolve_photos_service(
        ctx,
        username=username,
        session_dir=session_dir,
        http_proxy=http_proxy,
        https_proxy=https_proxy,
        no_verify_ssl=no_verify_ssl,
        output_format=output_format,
        log_level=log_level,
    )
    options = PhotoSyncOptions(
        directory, library=library, folder_structure=folder_structure
    )
    try:
        items = service_call(
            "Photos",
            lambda: adopt_photo_mirror(photos, options, apply=apply),
            account_name=api.account_name,
        )
    except (PhotosServiceException, OSError, sqlite3.Error) as err:
        raise CLIAbort(str(err)) from err
    if state.json_output:
        state.write_json([asdict(item) for item in items])
    else:
        state.console.print(
            console_table(
                "Photos mirror adoption",
                ["Path", "Status"],
                [(item.path, item.status) for item in items],
            )
        )


@app.command("shared-cleanup")
def photos_shared_cleanup(
    ctx: typer.Context,
    directory: Path = typer.Option(
        ..., "--directory", exists=True, file_okay=False, resolve_path=True
    ),
    library: str = typer.Option(..., "--library"),
    folder_structure: str = typer.Option("none", "--folder-structure"),
    move: bool = typer.Option(
        False, "--move", help="Move confirmed local orphans into recovery."
    ),
    username: UsernameOption = None,
    session_dir: SessionDirOption = None,
    http_proxy: HttpProxyOption = None,
    https_proxy: HttpsProxyOption = None,
    no_verify_ssl: NoVerifySslOption = False,
    output_format: OutputFormatOption = DEFAULT_OUTPUT_FORMAT,
    log_level: LogLevelOption = DEFAULT_LOG_LEVEL,
) -> None:
    """Report local Shared Library cleanup candidates without downloading media."""
    state, api, photos = _resolve_photos_service(
        ctx,
        username=username,
        session_dir=session_dir,
        http_proxy=http_proxy,
        https_proxy=https_proxy,
        no_verify_ssl=no_verify_ssl,
        output_format=output_format,
        log_level=log_level,
    )
    options = PhotoSyncOptions(
        directory, library=library, folder_structure=folder_structure
    )
    try:
        items = service_call(
            "Photos",
            lambda: shared_cleanup(photos, options, move=move),
            account_name=api.account_name,
        )
    except (PhotosServiceException, OSError, sqlite3.Error) as err:
        raise CLIAbort(str(err)) from err
    if state.json_output:
        state.write_json([asdict(item) for item in items])
    else:
        state.console.print(
            console_table(
                "Shared Library cleanup",
                ["Path", "Status", "Recovery ID"],
                [(item.path, item.status, item.recovery_id) for item in items],
            )
        )


@app.command("recovery")
def photos_recovery(
    directory: Path = typer.Option(
        ..., "--directory", exists=True, file_okay=False, resolve_path=True
    ),
    restore: str | None = typer.Option(
        None, "--restore", help="Restore one recovery ID without replacing files."
    ),
) -> None:
    """List local recovery files or restore one offline. Output is JSON."""
    try:
        items = (
            inspect_recovery(directory)
            if restore is None
            else [restore_photo(directory, restore)]
        )
    except (
        PhotosServiceException,
        OSError,
        sqlite3.Error,
        ValueError,
        TypeError,
        KeyError,
    ) as err:
        raise CLIAbort(str(err)) from err
    typer.echo(to_json_string([asdict(item) for item in items]))
