"""Optional shorter retention windows, independent of reporting."""

from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from math import isfinite

# Only these external types may expire early without a closed lease.
EVENT_WINDOWS = {
    "login_failures": "identity.login.failed",
    "auth_changes": "identity.auth.changed",
    "identity_updates": "identity.updated",
    "session_updates": "identity.session.updated",
}
SHORT_WINDOWS = ("completed_work", "released_allocations", *EVENT_WINDOWS)

LEASE_EVENTS = ("lease.acquired", "lease.released")
PROXY_EVENTS = (
    "proxy.reservation.created",
    "proxy.reservation.released",
    "proxy.allocation.draining",
    "proxy.allocation.released",
)


def validate_cleanup(batch_size: int, pause_seconds: float) -> None:
    if batch_size < 1:
        raise ValueError("cleanup_batch_size must be positive")
    if not isfinite(pause_seconds) or pause_seconds < 0:
        raise ValueError("cleanup_pause_seconds must be finite and nonnegative")


def completed_before(now: datetime, window: timedelta, name: str = "completed_work") -> datetime:
    """Keep the entire first hour even if maintenance runs in the middle of it."""
    if window <= timedelta(0):
        raise ValueError(f"{name} must be positive")
    return (now.astimezone(UTC) - window).replace(minute=0, second=0, microsecond=0)


def allocation_cutoffs(
    now: datetime, retention: Mapping[str, timedelta], closed_before: datetime | None
) -> tuple[datetime, datetime]:
    """Ordinary deadline and opt-in deadline in a space without live issuance keys."""
    history = now - retention["lease_history"]
    if closed_before is not None:
        history = max(history, closed_before)
    ordinary = min(history, now - retention["operation_keys"])
    window = retention.get("released_allocations")
    if window is None:
        return ordinary, ordinary
    return ordinary, max(ordinary, completed_before(now, window, "released_allocations"))


def event_cutoffs(now: datetime, retention: Mapping[str, timedelta]) -> dict[str, datetime]:
    """Only the extra interval beyond ordinary expiry, for these external events."""
    ordinary = now - retention["events"]
    result = {}
    for term, kind in EVENT_WINDOWS.items():
        if term in retention:
            cutoff = completed_before(now, retention[term], term)
            if cutoff > ordinary:
                result[kind] = cutoff
    return result
