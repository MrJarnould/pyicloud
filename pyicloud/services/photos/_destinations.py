"""Resolve independent Photos destination roots without crossing ownership scopes."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import unicodedata

from .exceptions import PhotosServiceException
from .state import SYNC_STATE_DIRECTORY


def _canonical_key(path: Path) -> tuple[str, ...]:
    return tuple(unicodedata.normalize("NFC", part).casefold() for part in path.parts)


def _overlap(first: Path, second: Path) -> bool:
    left, right = _canonical_key(first), _canonical_key(second)
    length = min(len(left), len(right))
    return left[:length] == right[:length]


def _resolve_root(path: Path) -> Path:
    try:
        return path.resolve(strict=False)
    except (OSError, RuntimeError) as exc:
        raise PhotosServiceException("Cannot resolve Photos destination root.") from exc


@dataclass(frozen=True, slots=True)
class DestinationRoots:
    """Canonical non-overlapping roots and their manifest path namespaces."""

    main: Path
    external: tuple[Path, ...]

    @classmethod
    def from_paths(
        cls, directory: Path, state_dir: Path, paths: tuple[Path | None, ...]
    ) -> DestinationRoots:
        """Validate all external roots before creating or locking any directory."""
        main = _resolve_root(directory)
        external: list[Path] = []
        for path in paths:
            if path is None:
                continue
            if not path.is_absolute():
                raise PhotosServiceException(
                    "Photos destination roots must be absolute."
                )
            root = _resolve_root(path)
            if SYNC_STATE_DIRECTORY in _canonical_key(root):
                raise PhotosServiceException(
                    "Photos destination overlaps internal sync state."
                )
            if _overlap(root, main) or _overlap(root, _resolve_root(state_dir)):
                raise PhotosServiceException(
                    "Photos destination roots must not overlap."
                )
            if root in external:
                continue
            if any(_overlap(root, existing) for existing in external):
                raise PhotosServiceException(
                    "Photos destination roots must not overlap."
                )
            cls.registry_path(root)
            external.append(root)
        return cls(main, tuple(external))

    def ordered(self) -> tuple[Path, ...]:
        """Get a stable acquisition order regardless of route or target."""
        return tuple(sorted((self.main, *self.external), key=_canonical_key))

    def location(self, locator: str) -> tuple[Path, str]:
        """Map a manifest locator to exactly one registered root and relative name."""
        path = Path(locator)
        if path.is_absolute():
            if locator != path.as_posix():
                raise PhotosServiceException(
                    "Refusing non-canonical Photos destination path."
                )
            for root in self.external:
                if path.is_relative_to(root):
                    relative = path.relative_to(root).as_posix()
                    break
            else:
                raise PhotosServiceException(
                    "Photos path is outside configured destination roots."
                )
        elif path.anchor:
            raise PhotosServiceException(
                "Refusing drive-relative Photos destination path."
            )
        else:
            root, relative = self.main, locator
        if (
            not relative
            or any(part in {"", ".", ".."} for part in relative.split("/"))
            or SYNC_STATE_DIRECTORY in _canonical_key(Path(relative))
        ):
            raise PhotosServiceException("Refusing unsafe Photos destination path.")
        if _resolve_root(root) != root:
            raise PhotosServiceException("Refusing redirected Photos destination root.")
        return root, relative

    @staticmethod
    def registry_path(root: Path) -> Path:
        """Reject invalid state paths before opening a registry or lock."""
        if _resolve_root(root) != root or (root.exists() and not root.is_dir()):
            raise PhotosServiceException(
                "Invalid or redirected Photos destination root."
            )
        state_dir = root / SYNC_STATE_DIRECTORY
        registry = state_dir / "paths.sqlite3"
        lock = state_dir / "writer.sqlite3"
        if state_dir.is_symlink() or registry.is_symlink() or lock.is_symlink():
            raise PhotosServiceException("Refusing redirected destination sync state.")
        if (state_dir.exists() and not state_dir.is_dir()) or any(
            path.exists() and not path.is_file() for path in (registry, lock)
        ):
            raise PhotosServiceException("Invalid Photos destination sync state.")
        return registry
