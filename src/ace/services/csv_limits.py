"""Shared finite CSV field-size limit and user-facing error translation."""

from __future__ import annotations

import csv
import threading

# Explicit finite ceiling below Windows 32-bit C long max (2,147,483,647) so
# long transcripts and exported code definitions round-trip safely while
# malformed unclosed-quote CSVs cannot consume unbounded memory.
CSV_FIELD_SIZE_LIMIT = 10 * 1024 * 1024  # 10,485,760 characters

_LOCK = threading.Lock()


def ensure_csv_field_size_limit(limit: int = CSV_FIELD_SIZE_LIMIT) -> int:
    """Thread-safely raise Python's process-global CSV field size limit."""
    with _LOCK:
        current = csv.field_size_limit()
        if current != limit:
            csv.field_size_limit(limit)
        return limit


def translate_csv_error(exc: csv.Error, limit: int = CSV_FIELD_SIZE_LIMIT) -> ValueError:
    """Convert ``csv.Error`` into a clear, user-facing ``ValueError``."""
    message = str(exc)
    if "field larger than field limit" in message.lower():
        return ValueError(
            "A cell in this CSV exceeds ACE's maximum supported field size "
            f"({limit:,} characters)."
        )
    return ValueError(f"Could not read CSV file: {message}")
