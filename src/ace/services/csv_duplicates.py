"""Compare CSV responses without rewriting labels or retaining full project text."""

import hashlib
import json
import re
import sqlite3
from collections import defaultdict
from collections.abc import Callable


def _label_key(label: str) -> str:
    """Ignore redundant decimal zeros; all other spelling remains significant."""
    if re.fullmatch(r"[+-]?[0-9]+\.[0-9]+", label):
        return label.rstrip("0").rstrip(".")
    return label


def _row_signature(text: str, headings, metadata) -> bytes:
    # Hash text separately so the compact serialisation never copies it again.
    payload = [hashlib.sha256(text.encode("utf-8")).hexdigest(), headings or [], metadata or {}]
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(encoded.encode("utf-8")).digest()


class CSVRowIndex:
    """An import-transaction-local index of labels and lazily computed signatures."""

    def __init__(self, conn: sqlite3.Connection, check_cancel: Callable[[], None]):
        self.conn = conn
        self.check_cancel = check_cancel
        self.pending: dict[str, list[str]] = defaultdict(list)
        self.signatures: dict[str, set[bytes]] = {}
        for row in conn.execute("SELECT id, display_id FROM source WHERE source_type = 'row'"):
            check_cancel()
            self.pending[_label_key(row["display_id"])].append(row["id"])

    def signatures_for(self, label: str) -> set[bytes]:
        key = _label_key(label)
        if key not in self.signatures:
            signatures = self.signatures[key] = set()
            for source_id in self.pending.pop(key, ()):
                self.check_cancel()
                row = self.conn.execute(
                    "SELECT c.content_text, c.section_headings_json, s.metadata_json "
                    "FROM source s JOIN source_content c ON c.source_id = s.id WHERE s.id = ?",
                    (source_id,),
                ).fetchone()
                if row is None:
                    raise ValueError("An existing response has no stored text. The import was cancelled.")
                signatures.add(_row_signature(
                    row["content_text"],
                    json.loads(row["section_headings_json"]) if row["section_headings_json"] else [],
                    json.loads(row["metadata_json"]) if row["metadata_json"] else {},
                ))
        return self.signatures[key]

    def classify(self, label: str, text: str, headings, metadata) -> tuple[bool, bool]:
        """Return (identical, same-ID/different-data), reserving each new row."""
        signatures = self.signatures_for(label)
        signature = _row_signature(text, headings, metadata)
        identical = signature in signatures
        changed = bool(signatures) and not identical
        signatures.add(signature)
        return identical, changed
