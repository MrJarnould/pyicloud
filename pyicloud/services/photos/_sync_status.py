"""Machine-readable outcomes for Photos sync and watch."""

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True, slots=True)
class AlbumScanIssue:
    """One exhausted album whose distinct count disagrees with its inventory."""

    name: str
    expected_count: int
    observed_count: int
    album_id: str | None = None

    def as_dict(self) -> dict[str, Any]:
        """Expose counts without including private asset identifiers."""
        return {
            "name": self.name,
            "album_id": self.album_id,
            "expected_count": self.expected_count,
            "observed_count": self.observed_count,
        }


def sync_status(
    complete: bool, completion_reason: str | None, failed_count: int
) -> str:
    """Distinguish safe planned stops from incomplete or failed work."""
    if completion_reason == "remote-deletion-uncertain":
        return "uncertain"
    if failed_count:
        return "failed"
    if completion_reason == "until-found" or (
        complete and completion_reason == "latest"
    ):
        return "bounded"
    if completion_reason in {"retention-recheck", "rendition-fallback"} or (
        complete and completion_reason in {"awaiting-second-scan", "cleanup-deferred"}
    ):
        return "deferred"
    return "complete" if complete else "incomplete"


def sync_succeeded(status: str) -> bool:
    """Only fulfilled work and deliberate safety deferrals are successful."""
    return status in {"complete", "bounded", "deferred"}
