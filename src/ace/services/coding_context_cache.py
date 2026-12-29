"""Reuse project-wide coding data while SQLite reports no external writes."""

import sqlite3
import threading
from collections import OrderedDict
from collections.abc import Callable
from hashlib import sha256
from pathlib import Path

from ace.db.revisions import revisions
from ace.db.uri import existing_database_uri

# Retain a working set of long transcripts while bounding the copied units.
_MAX_SENTENCE_CHARS = 1_000_000
_MAX_SENTENCE_UNITS = 20_000


def _open_observer(path: Path) -> sqlite3.Connection:
    # A persistent observer may be the last connection to close. SQLite needs
    # a writable handle to checkpoint the WAL into the standalone project file.
    # query_only still prevents application writes through the observer.
    conn = sqlite3.connect(
        existing_database_uri(path, readonly=False), uri=True, check_same_thread=False,
    )
    conn.execute("PRAGMA query_only = ON")
    return conn


class CodingContextCache:
    """Keep one project/coder snapshot behind a persistent SQLite observer.

    ``PRAGMA data_version`` is meaningful only on the same connection. Every
    ACE request and other runtime writes through a different connection, so a
    dedicated observer notices both local and external commits without a scan.
    The observer never holds a read transaction between requests.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._path: str | None = None
        self._file_id: tuple[int, int] | None = None
        self._observer: sqlite3.Connection | None = None
        self._snapshot: tuple[str, int, dict, dict | None] | None = None
        self._sentence_lock = threading.Lock()
        self._sentence_project = None
        self._sentence_units: OrderedDict[
            tuple[str, bytes, tuple[tuple[int, int], ...]],
            tuple[tuple[dict, ...], int],
        ] = OrderedDict()
        self._sentence_chars = 0
        self._sentence_unit_count = 0
        self._cue_lock = threading.Lock()
        self.cue_generation = 0
        self._cue_project: tuple[str, int, int] | None = None
        self._cue_observer: sqlite3.Connection | None = None
        self._cue_conn: sqlite3.Connection | None = None
        self._cue_state: tuple[int, bytes, bytes | None] | None = None

    def get(
        self,
        project_path: str,
        coder_id: str,
        load: Callable[[], dict],
        refresh: Callable[[dict, set[str]], dict] | None = None,
    ) -> dict:
        """Reuse unaffected queries when transactional revisions are available."""
        with self._lock:
            self._observe_project_locked(project_path)
            assert self._observer is not None
            version = self._observer.execute("PRAGMA data_version").fetchone()[0]
            previous = None
            if self._snapshot is not None:
                cached_coder, cached_version, cached_data, previous = self._snapshot
                if cached_coder == coder_id and cached_version == version:
                    return cached_data
                if cached_coder != coder_id:
                    previous = None

            # A concurrent commit during the scan could leave a mixed or stale
            # snapshot. Retry once; if writes continue, serve the fresh read
            # without retaining it as the next request's cache entry.
            current = revisions(self._observer)
            if current and previous and refresh:
                changed = {key for key in current if current[key] != previous[key]}
                if changed & {"metadata", "sources"} or not changed:
                    data = load()
                else:
                    data = {**cached_data, **refresh(cached_data, changed)}
            else:
                data = load()
            after = self._observer.execute("PRAGMA data_version").fetchone()[0]
            if after != version:
                current = revisions(self._observer)
                data = load()
                version = after
                after = self._observer.execute("PRAGMA data_version").fetchone()[0]
            if after == version:
                self._snapshot = (coder_id, after, data, current)
            else:
                self._snapshot = None
            return data

    def get_sentence_units(
        self,
        project_path: str,
        source_id: str,
        text: str,
        heading_spans: tuple[tuple[int, int], ...],
    ) -> list[dict]:
        """Reuse costly segmentation for unchanged source text within this project.

        Return fresh dictionaries because callers may later modify their units.
        Short sources do not benefit enough to occupy the cache.
        """
        from ace.services.text_splitter import split_into_units

        if len(text) < 1024 or len(text) > _MAX_SENTENCE_CHARS:
            return split_into_units(text, heading_spans)

        key = (source_id, sha256(text.encode("utf-8")).digest(), heading_spans)
        stat = Path(project_path).stat()
        identity = (project_path, stat.st_dev, stat.st_ino)
        with self._sentence_lock:
            if identity != self._sentence_project:
                self._clear_sentences_locked()
                self._sentence_project = identity
            cached = self._sentence_units.get(key)
            if cached is not None:
                self._sentence_units.move_to_end(key)
                return [unit.copy() for unit in cached[0]]

        units = split_into_units(text, heading_spans)
        if len(units) > _MAX_SENTENCE_UNITS:
            return units

        with self._sentence_lock:
            try:
                stat = Path(project_path).stat()
            except OSError:
                # A project can be moved or replaced while this request is
                # splitting text already read from its database connection.
                return units
            if (
                self._sentence_project == identity == (project_path, stat.st_dev, stat.st_ino)
                and key not in self._sentence_units
            ):
                while (
                    self._sentence_chars + len(text) > _MAX_SENTENCE_CHARS
                    or self._sentence_unit_count + len(units) > _MAX_SENTENCE_UNITS
                ):
                    _, (removed_units, removed_chars) = self._sentence_units.popitem(last=False)
                    self._sentence_chars -= removed_chars
                    self._sentence_unit_count -= len(removed_units)
                self._sentence_units[key] = (tuple(unit.copy() for unit in units), len(text))
                self._sentence_chars += len(text)
                self._sentence_unit_count += len(units)
        return units

    def get_code_cues(
        self,
        project_path: str,
        sentence_text: str,
        *,
        limit: int = 3,
        generation: int | None = None,
    ) -> list[dict]:
        """Rank codebook cues using a per-project in-memory FTS5 index.

        Unrelated writes leave the codebook revision unchanged. After code
        edits or when revisions are unavailable, compare a hash of active
        names and definitions before rebuilding the FTS table.
        """
        from ace.services.code_cues import (
            _create_temp_index,
            _fetch_active_codes,
            _hash_active_codes,
            _populate_temp_index,
            _query_temp_index,
            _tokens,
        )

        if generation is None:
            generation = self.cue_generation
        query_tokens = _tokens(sentence_text)
        if not query_tokens or limit <= 0:
            return []

        with self._cue_lock:
            # close() may have retired this job while it waited for a thread
            # or tokenised its sentence. Never reopen the previous database.
            if generation != self.cue_generation:
                return []
            path = Path(project_path)
            stat = path.stat()
            identity = (project_path, stat.st_dev, stat.st_ino)
            if self._cue_project != identity:
                self._close_cues_locked()
                self._cue_observer = _open_observer(path)
                self._cue_observer.row_factory = sqlite3.Row
                self._cue_project = identity
            conn = self._cue_observer
            assert conn is not None
            version = conn.execute("PRAGMA data_version").fetchone()[0]

            if self._cue_conn is None:
                cue_conn = sqlite3.connect(":memory:", check_same_thread=False)
                cue_conn.row_factory = sqlite3.Row
                if not _create_temp_index(cue_conn):
                    cue_conn.close()
                    return []
                self._cue_conn = cue_conn
                self._cue_state = None

            if self._cue_state is None or self._cue_state[0] != version:
                stamp = revisions(conn)
                token = stamp["codes"] if stamp else None
                if token and self._cue_state and self._cue_state[2] == token:
                    self._cue_state = (version, self._cue_state[1], token)
                    return _query_temp_index(self._cue_conn, query_tokens, limit=limit)
                try:
                    rows = _fetch_active_codes(conn)
                    digest = _hash_active_codes(rows)
                    if self._cue_state is None or self._cue_state[1] != digest:
                        _populate_temp_index(self._cue_conn, rows)
                except sqlite3.OperationalError:
                    self._close_cue_index_locked()
                    return []
                after = conn.execute("PRAGMA data_version").fetchone()[0]
                self._cue_state = (after, digest, token) if after == version else None

            return _query_temp_index(self._cue_conn, query_tokens, limit=limit)

    def _close_cues_locked(self) -> None:
        self._close_cue_index_locked()
        if self._cue_observer is not None:
            self._cue_observer.close()
        self._cue_observer = None
        self._cue_project = None

    def _close_cue_index_locked(self) -> None:
        if self._cue_conn is not None:
            self._cue_conn.close()
        self._cue_conn = None
        self._cue_state = None

    def _observe_project_locked(self, project_path: str) -> None:
        stat = Path(project_path).stat()
        file_id = (stat.st_dev, stat.st_ino)
        if self._path != project_path or self._file_id != file_id:
            self._close_locked()
            self._observer = _open_observer(Path(project_path))
            self._path = project_path
            self._file_id = file_id

    def close(self) -> None:
        with self._sentence_lock:
            self._clear_sentences_locked()
        with self._cue_lock:
            self.cue_generation += 1
            self._close_cues_locked()
        with self._lock:
            self._close_locked()

    def _close_locked(self) -> None:
        if self._observer is not None:
            self._observer.close()
        self._observer = None
        self._path = None
        self._file_id = None
        self._snapshot = None

    def _clear_sentences_locked(self) -> None:
        self._sentence_project = None
        self._sentence_units.clear()
        self._sentence_chars = 0
        self._sentence_unit_count = 0
