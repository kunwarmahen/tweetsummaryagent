"""One clock for the whole app: timezone-aware UTC.

sqlmodel >= 0.0.50 rejects naive datetimes on write and in filters, and returns aware UTC on
read. The on-disk SQLite format is unchanged (UTC, no offset), so rows written by older
versions read back correctly as UTC.
"""
from datetime import datetime, timezone


def utcnow() -> datetime:
    return datetime.now(timezone.utc)
