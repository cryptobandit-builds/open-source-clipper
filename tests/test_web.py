import io

import pytest

pytest.importorskip("flask")

from web import server  # noqa: E402


@pytest.fixture
def client():
    server.app.config["TESTING"] = True
    return server.app.test_client()


def test_index_served(client):
    r = client.get("/")
    assert r.status_code == 200 and b"dropzone" in r.data
    assert b"GLM 5.3 Flash" in r.data and b"audience_location" in r.data


def test_config(client):
    data = client.get("/api/config").get_json()
    assert data["min_seconds"] == 30 and "ollama" in data["providers"]


def test_requires_input(client):
    r = client.post("/api/jobs", data={})
    assert r.status_code == 400


def test_rejects_bad_url(client):
    r = client.post("/api/jobs", data={"url": "https://example.com/x"})
    assert r.status_code == 400


def test_rejects_bad_extension(client):
    r = client.post("/api/jobs", data={"video": (io.BytesIO(b"x"), "notes.txt")},
                    content_type="multipart/form-data")
    assert r.status_code == 400


def test_rejects_bad_lengths(client):
    r = client.post("/api/jobs", data={"url": "https://youtu.be/abcdefghijk", "min_seconds": "90", "max_seconds": "30"})
    assert r.status_code == 400


def test_upload_is_queued(client, monkeypatch):
    queued = []
    monkeypatch.setattr(server._queue, "put", queued.append)
    r = client.post("/api/jobs", data={"video": (io.BytesIO(b"x"), "talk.mp4")},
                    content_type="multipart/form-data")
    assert r.status_code == 202
    job = r.get_json()
    assert job["status"] == "queued" and queued == [job["id"]]
    assert client.get(f"/api/jobs/{job['id']}/files/../../etc/passwd").status_code == 404
