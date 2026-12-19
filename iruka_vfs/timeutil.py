from __future__ import annotations

from datetime import datetime, timezone


def utc_now() -> datetime:
    """Current UTC time without tzinfo.

    The timestamp columns are ``DateTime`` without a time zone and hold UTC, which is what
    ``datetime.utcnow()`` returned before Python deprecated it.
    """
    return datetime.now(timezone.utc).replace(tzinfo=None)


__all__ = ["utc_now"]
