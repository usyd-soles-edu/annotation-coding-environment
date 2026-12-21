"""Single active editor tab lease per open project."""

from __future__ import annotations

from threading import Lock


class ActiveEditorTabLease:
    """Tracks the single active coding/audit tab ID for each project path.

    The server only enforces the lease when a request supplies the
    ``X-Ace-Tab-Id`` header, keeping direct API calls and tests unaffected.
    """

    def __init__(self) -> None:
        self._owners: dict[str, str] = {}
        self._lock = Lock()

    def claim(self, project_path: str, tab_id: str, *, force: bool = False) -> tuple[bool, str]:
        """Attempt to claim ownership for ``tab_id``.

        Returns ``(is_owner, current_owner_tab_id)``.
        """
        with self._lock:
            current = self._owners.get(project_path)
            if current is None or current == tab_id or force:
                self._owners[project_path] = tab_id
                return True, tab_id
            return False, current

    def release(self, project_path: str, tab_id: str) -> bool:
        """Release ownership if ``tab_id`` currently holds it."""
        with self._lock:
            if self._owners.get(project_path) == tab_id:
                del self._owners[project_path]
                return True
            return False

    def clear_project(self, project_path: str) -> None:
        """Clear any active tab lease for ``project_path``."""
        with self._lock:
            self._owners.pop(project_path, None)

    def current_owner(self, project_path: str) -> str | None:
        with self._lock:
            return self._owners.get(project_path)

    def is_allowed(self, project_path: str, tab_id: str) -> bool:
        """Return False only when a different tab actively owns ``project_path``."""
        with self._lock:
            current = self._owners.get(project_path)
            return current is None or current == tab_id
