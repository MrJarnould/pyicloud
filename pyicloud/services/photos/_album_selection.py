"""Shared validation for operations that select an album's media."""

from typing import TypeVar

from .exceptions import PhotosServiceException

_Album = TypeVar("_Album")


def require_selectable_album(album: _Album) -> _Album:
    """Reject folders while preserving ordinary lookup misses."""
    if getattr(album, "is_folder", False) is True:
        raise PhotosServiceException(
            "Photo folders cannot be selected as albums. "
            "Select an album inside the folder."
        )
    return album
