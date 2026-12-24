"""Unit and route tests for single active editor tab enforcement (#410)."""

from fastapi.testclient import TestClient

from ace.app import create_app
from ace.db.connection import create_project
from ace.models.assignment import add_assignment
from ace.models.codebook import add_code
from ace.models.project import list_coders
from ace.models.source import add_source
from ace.services.active_tab import ActiveEditorTabLease


def test_lease_claim_takeover_and_release():
    lease = ActiveEditorTabLease()
    assert lease.claim("/p.ace", "tab-a") == (True, "tab-a")
    assert lease.claim("/p.ace", "tab-a") == (True, "tab-a")
    assert lease.claim("/p.ace", "tab-b") == (False, "tab-a")
    assert lease.is_allowed("/p.ace", "tab-a") is True
    assert lease.is_allowed("/p.ace", "tab-b") is False

    # Force takeover moves ownership atomically.
    assert lease.claim("/p.ace", "tab-b", force=True) == (True, "tab-b")
    assert lease.is_allowed("/p.ace", "tab-a") is False
    assert lease.is_allowed("/p.ace", "tab-b") is True

    # Release by non-owner does nothing.
    assert lease.release("/p.ace", "tab-a") is False
    assert lease.current_owner("/p.ace") == "tab-b"

    # Release by owner frees the project.
    assert lease.release("/p.ace", "tab-b") is True
    assert lease.current_owner("/p.ace") is None
    assert lease.is_allowed("/p.ace", "tab-a") is True

    # Stale release beacon with an older seq must not clear a reloaded lease.
    assert lease.claim("/p.ace", "tab-c", seq=0) == (True, "tab-c")
    assert lease.claim("/p.ace", "tab-c", seq=1) == (True, "tab-c")
    assert lease.release("/p.ace", "tab-c", seq=0) is False
    assert lease.current_owner("/p.ace") == "tab-c"
    assert lease.release("/p.ace", "tab-c", seq=1) is True
    assert lease.current_owner("/p.ace") is None


def test_displaced_tab_writes_and_navigation_are_rejected(tmp_path):
    project = tmp_path / "lease.ace"
    conn = create_project(str(project), "Lease test")
    coder_id = list_coders(conn)[0]["id"]
    source_id = add_source(conn, "S1", "Hello world.", "row")
    add_assignment(conn, source_id, coder_id)
    add_code(conn, "Alpha", "#112233")
    conn.close()

    other_project = tmp_path / "other.ace"
    conn2 = create_project(str(other_project), "Other test")
    conn2.close()

    app = create_app()
    with TestClient(app, base_url="http://127.0.0.1:8080") as client:
        app.state.project_path = str(project)
        app.state.coder_id = coder_id

        # Blank tab_id is rejected.
        bad = client.post("/api/runtime/editor-tab/claim", data={"tab_id": "   "})
        assert bad.status_code == 400

        # Tab A claims ownership.
        r1 = client.post("/api/runtime/editor-tab/claim", data={"tab_id": "tab-a"})
        assert r1.status_code == 200
        assert r1.json() == {"ok": True, "active": True, "owner": "tab-a"}

        # Tab B cannot claim without force.
        r2 = client.post("/api/runtime/editor-tab/claim", data={"tab_id": "tab-b"})
        assert r2.status_code == 200
        assert r2.json() == {"ok": True, "active": False, "owner": "tab-a"}

        # Safe GET passes through even for a displaced tab header.
        get_ok = client.get("/code", headers={"X-Ace-Tab-Id": "tab-b"})
        assert get_ok.status_code == 200

        # Displaced Tab B writes and navigation are rejected with 409.
        for method, url, data in [
            ("POST", "/api/codes", {"name": "Beta", "current_index": 0}),
            ("PUT", f"/api/source-note/{source_id}", {"note_text": "Rejected"}),
            ("POST", "/api/navigation", {"current_index": 0, "target_index": 0}),
            ("POST", "/api/undo", {"current_index": 0}),
        ]:
            resp = client.request(
                method, url, data=data, headers={"X-Ace-Tab-Id": "tab-b"}
            )
            assert resp.status_code == 409, (method, url, resp.status_code)
            assert resp.headers.get("X-Ace-Tab-Displaced") == "1"
            assert resp.headers.get("HX-Reswap") == "none"

        # Requests without X-Ace-Tab-Id keep working for API clients/tests.
        no_header = client.put(
            f"/api/source-note/{source_id}",
            data={"note_text": "Allowed direct call"},
        )
        assert no_header.status_code == 200

        # Active Tab A succeeds.
        allowed = client.post(
            "/api/codes",
            data={"name": "Beta", "current_index": 0},
            headers={"X-Ace-Tab-Id": "tab-a"},
        )
        assert allowed.status_code == 200

        # Reopening the SAME project preserves the active lease.
        same_open = client.post("/api/project/open", data={"path": str(project)})
        assert same_open.status_code == 200
        assert app.state.active_editor_tabs.current_owner(str(project)) == "tab-a"

        # Non-owner release does not clear the lease.
        rel_b = client.post("/api/runtime/editor-tab/release", data={"tab_id": "tab-b"})
        assert rel_b.status_code == 200
        assert rel_b.json() == {"ok": True, "released": False}

        # Owner release clears it.
        rel_a = client.post("/api/runtime/editor-tab/release", data={"tab_id": "tab-a"})
        assert rel_a.status_code == 200
        assert rel_a.json() == {"ok": True, "released": True}

        # Re-claim and verify force takeover.
        client.post("/api/runtime/editor-tab/claim", data={"tab_id": "tab-a"})
        takeover = client.post(
            "/api/runtime/editor-tab/claim",
            data={"tab_id": "tab-b", "force": "true"},
        )
        assert takeover.status_code == 200
        assert takeover.json() == {"ok": True, "active": True, "owner": "tab-b"}

        displaced = client.post(
            "/api/codes/folder",
            data={"name": "Displaced folder", "current_index": 0},
            headers={"X-Ace-Tab-Id": "tab-a"},
        )
        assert displaced.status_code == 409
        assert displaced.headers.get("X-Ace-Tab-Displaced") == "1"

        # Opening a DIFFERENT project clears the lease for the newly opened file.
        app.state.active_editor_tabs.claim(str(other_project), "stale-tab")
        other_open = client.post("/api/project/open", data={"path": str(other_project)})
        assert other_open.status_code == 200
        assert app.state.active_editor_tabs.current_owner(str(other_project)) is None


def test_late_release_after_project_switch_frees_the_old_project(tmp_path):
    project = tmp_path / "first.ace"
    other = tmp_path / "second.ace"
    create_project(str(project), "First").close()
    create_project(str(other), "Second").close()
    app = create_app()
    with TestClient(app, base_url="http://127.0.0.1:8080") as client:
        lease = app.state.active_editor_tabs
        app.state.project_path = str(project)
        client.post("/api/runtime/editor-tab/claim", data={"tab_id": "tab-a", "seq": 0})

        # The same tab moves to another project before its release arrives.
        app.state.project_path = str(other)
        client.post("/api/runtime/editor-tab/claim", data={"tab_id": "tab-a", "seq": 1})
        late = client.post("/api/runtime/editor-tab/release", data={"tab_id": "tab-a", "seq": 0})

        assert late.json() == {"ok": True, "released": True}
        assert lease.current_owner(str(project)) is None
        # The newer page's lease must survive the older page's release.
        assert lease.current_owner(str(other)) == "tab-a"


def test_opening_project_by_link_clears_only_a_switched_projects_lease(tmp_path):
    paths = []
    for name in ("first", "second"):
        path = tmp_path / f"{name}.ace"
        conn = create_project(str(path), name)
        add_source(conn, "S1", "Hello world.", "row")
        conn.close()
        paths.append(str(path))
    first, second = paths
    app = create_app()
    with TestClient(app, base_url="http://127.0.0.1:8080") as client:
        lease = app.state.active_editor_tabs
        assert client.get("/code", params={"open": first}).status_code == 200
        lease.claim(first, "tab-a")

        # Reopening the current project keeps the active tab in charge.
        assert client.get("/code", params={"open": first}).status_code == 200
        assert lease.current_owner(first) == "tab-a"

        # Leaving and returning must not find the old owner still there.
        assert client.get("/code", params={"open": second}).status_code == 200
        assert client.get("/code", params={"open": first}).status_code == 200
        assert lease.current_owner(first) is None
