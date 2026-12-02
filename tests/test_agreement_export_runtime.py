"""Agreement downloads hold a stable snapshot and clean their worker output."""

import asyncio
import csv
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from io import StringIO
from pathlib import Path
import threading
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from starlette.requests import Request

from ace.app import create_app
from ace.routes import api_agreement, api_support
from ace.services.agreement_types import (
    AgreementDataset, CoderInfo, MatchedAnnotation, MatchedCode, MatchedSource,
)


def _install_dataset(app, name="Original"):
    dataset = AgreementDataset(
        [MatchedSource("key", 'Source, "é🐨"\n' + name, "text")],
        [CoderInfo("a", "Alice, A", "a.ace"), CoderInfo("b", "Bob", "b.ace")],
        [MatchedCode("Code\n" + name)],
        [MatchedAnnotation("key", coder, "Code\n" + name, start, start + 1)
         for start, coder in [(3, "b"), (0, "b"), (0, "a"), (3, "a")]], [],
    )
    app.state.agreement_loader = SimpleNamespace(file_count=2, _files=[])
    app.state.agreement_dataset = dataset
    return dataset


def _expected_csv(dataset):
    output = StringIO()
    writer = csv.writer(output)
    writer.writerow(["export_date", "coders", "n_sources", "n_codes", "source_id",
                     "start_offset", "end_offset", "coder_id", "code_name", "source_key"])
    for start, coder in [(0, "a"), (0, "b"), (3, "a"), (3, "b")]:
        writer.writerow([date.today().isoformat(), "Alice, A, Bob", 1, 1,
                         dataset.sources[0].display_id, start, start + 1, coder,
                         dataset.codes[0].name, "key"])
    return output.getvalue().encode("utf-8")


def _temp_paths(monkeypatch, tmp_path):
    original = api_support.tempfile.NamedTemporaryFile
    paths = []

    def capture(*args, **kwargs):
        kwargs["dir"] = tmp_path
        file = original(*args, **kwargs)
        paths.append(Path(file.name))
        return file

    monkeypatch.setattr(api_support.tempfile, "NamedTemporaryFile", capture)
    return paths


def test_raw_export_keeps_requests_responsive_and_original_snapshot(tmp_path, monkeypatch):
    entered, release = threading.Event(), threading.Event()
    original_writer = csv.writer

    def blocked_writer(*args, **kwargs):
        if not entered.is_set():
            entered.set()
            assert release.wait(10)
        return original_writer(*args, **kwargs)

    app = create_app()
    paths = _temp_paths(monkeypatch, tmp_path)
    with TestClient(app) as client:
        dataset = _install_dataset(app)
        expected = _expected_csv(dataset)
        monkeypatch.setattr(csv, "writer", blocked_writer)
        with ThreadPoolExecutor(max_workers=2) as pool:
            download = pool.submit(client.get, "/api/agreement/export/raw")
            try:
                assert entered.wait(5)
                # This request must finish while the writer is still blocked.
                clear = pool.submit(client.post, "/api/agreement/clear")
                assert clear.result(timeout=2).status_code == 204
                replacement = _install_dataset(app, "Replacement")
            finally:
                release.set()
            response = download.result(timeout=10)
        assert response.status_code == 200
        assert response.content == expected
        assert response.headers["content-disposition"] == 'attachment; filename="agreement_raw_data.csv"'
        assert client.get("/api/agreement/export/raw").content == _expected_csv(replacement)
    assert len(paths) == 2 and all(not p.exists() for p in paths)


def test_raw_export_cleans_failed_writer(tmp_path, monkeypatch):
    paths = _temp_paths(monkeypatch, tmp_path)

    def fail(*_args, **_kwargs):
        raise RuntimeError("CSV writer failed")

    monkeypatch.setattr(csv, "writer", fail)
    app = create_app()
    with TestClient(app, raise_server_exceptions=False) as client:
        _install_dataset(app)
        assert client.get("/api/agreement/export/raw").status_code == 500
    assert len(paths) == 1 and not paths[0].exists()


def test_raw_export_cleans_after_repeated_request_cancellation(tmp_path, monkeypatch):
    entered, release, finished = threading.Event(), threading.Event(), threading.Event()
    paths = _temp_paths(monkeypatch, tmp_path)
    original_writer = csv.writer

    def blocked_writer(*args, **kwargs):
        entered.set()
        assert release.wait(10)
        finished.set()
        return original_writer(*args, **kwargs)

    monkeypatch.setattr(csv, "writer", blocked_writer)
    app = create_app()
    _install_dataset(app)

    async def run():
        task = asyncio.create_task(api_agreement.agreement_export_raw(Request({"type": "http", "app": app})))
        try:
            assert await asyncio.to_thread(entered.wait, 2)
            task.cancel()
            await asyncio.sleep(0)
            task.cancel()
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert await asyncio.to_thread(finished.wait, 2)

    asyncio.run(run())  # waits for the actual worker, including its cleanup
    assert len(paths) == 1 and not paths[0].exists()
