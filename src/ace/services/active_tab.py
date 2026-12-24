"""Single active editor tab lease per open project."""

from __future__ import annotations

from dataclasses import dataclass
from threading import Lock


@dataclass
class _LeaseEntry:
    tab_id: str
    seq: int = 0


class ActiveEditorTabLease:
    """Tracks the single active coding/audit tab ID for each project path.

    The server only enforces the lease when a request supplies the
    ``X-Ace-Tab-Id`` header, keeping direct API calls and tests unaffected.
    ``seq`` prevents a delayed unload beacon from an earlier same-tab page
    from releasing a lease already bumped by the reloaded page.
    """

    def __init__(self) -> None:
        self._owners: dict[str, _LeaseEntry] = {}
        self._lock = Lock()

    def claim(
        self,
        project_path: str,
        tab_id: str,
        *,
        force: bool = False,
        seq: int = 0,
    ) -> tuple[bool, str]:
        """Attempt to claim ownership for ``tab_id``.

        Returns ``(is_owner, current_owner_tab_id)``.
        """
        with self._lock:
            current = self._owners.get(project_path)
            if current is None or current.tab_id == tab_id or force:
                next_seq = max(seq, current.seq) if (current and current.tab_id == tab_id) else seq
                self._owners[project_path] = _LeaseEntry(tab_id=tab_id, seq=next_seq)
                return True, tab_id
            return False, current.tab_id

    def release(self, project_path: str, tab_id: str, *, seq: int | None = None) -> bool:
        """Release ownership if ``tab_id`` currently holds it at ``<= seq``."""
        with self._lock:
            current = self._owners.get(project_path)
            if current is None or current.tab_id != tab_id:
                return False
            if seq is not None and seq < current.seq:
                return False
            del self._owners[project_path]
            return True

    def release_tab(self, tab_id: str, *, seq: int | None = None) -> bool:
        """Release every project ``tab_id`` holds at ``<= seq``.

        An unload beacon can arrive after the open project has changed, so it
        must not depend on which project is current. ``seq`` rises with each
        same-tab page, which protects a lease claimed by a newer page.
        """
        with self._lock:
            stale = [
                path for path, entry in self._owners.items()
                if entry.tab_id == tab_id and (seq is None or seq >= entry.seq)
            ]
            for path in stale:
                del self._owners[path]
            return bool(stale)

    def clear_project(self, project_path: str) -> None:
        """Clear any active tab lease for ``project_path``."""
        with self._lock:
            self._owners.pop(project_path, None)

    def current_owner(self, project_path: str) -> str | None:
        with self._lock:
            entry = self._owners.get(project_path)
            return entry.tab_id if entry is not None else None

    def is_allowed(self, project_path: str, tab_id: str) -> bool:
        """Return False only when a different tab actively owns ``project_path``."""
        with self._lock:
            entry = self._owners.get(project_path)
            return entry is None or entry.tab_id == tab_id
