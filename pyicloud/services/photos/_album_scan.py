"""Track independent album stopping thresholds within a deduplicated export."""

from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class AlbumEarlyStop:
    """An album whose traversal reached the requested early-stop threshold."""

    name: str
    observed_count: int
    consecutive_current: int
    album_id: str | None = None

    def as_dict(self) -> dict[str, Any]:
        """Return the stopping evidence for reporting."""
        return {
            "name": self.name,
            "album_id": self.album_id,
            "observed_count": self.observed_count,
            "consecutive_current": self.consecutive_current,
        }


@dataclass
class AlbumScanProgress:
    """Deduplicate exports but count each album's eligible assets independently."""

    limit: int | None = None
    stopped: list[AlbumEarlyStop] = field(default_factory=list)
    _outcomes: dict[str, bool | None] = field(default_factory=dict)

    def record(self, asset_id: str, current: bool | None) -> None:
        """Record current, non-current or deliberately excluded work."""
        if self.limit is not None:
            self._outcomes[asset_id] = current

    def scan(self, album: Any, assets: Iterator[Any]) -> Iterator[Any]:
        """Yield new assets and evaluate cached outcomes in this album's order."""
        consecutive = 0
        observed = 0
        for asset in assets:
            observed += 1
            if asset.id not in self._outcomes:
                # Any early exit from processing defaults to non-current.
                self._outcomes[asset.id] = False
                yield asset
            if self.limit is None:
                continue
            current = self._outcomes[asset.id]
            if current is None:
                continue
            consecutive = consecutive + 1 if current else 0
            if consecutive >= self.limit:
                self.stopped.append(
                    AlbumEarlyStop(
                        getattr(album, "name", "All Photos"),
                        observed,
                        consecutive,
                        getattr(album, "id", None),
                    )
                )
                return
