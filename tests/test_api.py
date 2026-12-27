"""FastAPI endpoint integration tests for AI Video Studio."""
from __future__ import annotations

import io
import threading
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from app import config, main, store


@pytest.fixture()
def client(tmp_path: Path, monkeypatch):
    proj_root = tmp_path / "projects"
    proj_root.mkdir()
    settings_file = tmp_path / "settings.json"
    monkeypatch.setattr(store, "PROJECTS_DIR", proj_root)
    monkeypatch.setattr(config, "PROJECTS_DIR", proj_root)
    monkeypatch.setattr(config, "SETTINGS_FILE", settings_file)
    monkeypatch.setattr(config, "_SETTINGS_CACHE", {"mtime": None, "data": None})
    main.JOBS.clear()
    return TestClient(main.app)


def test_health_and_settings_masking(client: TestClient):
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json()["ok"] is True

    r2 = client.post("/api/settings", json={"llm": {"api_key": "sk-secret-123", "provider": "deepseek", "model": "deepseek-chat"}})
    assert r2.status_code == 200
    assert r2.json()["llm"]["api_key"] == "***"

    # Saving masked value "***" must not overwrite real secret
    r3 = client.post("/api/settings", json={"llm": {"api_key": "***", "model": "deepseek-reasoner"}})
    assert r3.status_code == 200
    assert config.load_settings()["llm"]["api_key"] == "sk-secret-123"
    assert config.load_settings()["llm"]["model"] == "deepseek-reasoner"


def test_project_crud_and_active_job_cancel_on_delete(client: TestClient):
    r = client.post("/api/projects", json={"name": "测试项目A"})
    assert r.status_code == 200
    pid = r.json()["id"]
    assert r.json()["active_job_id"] is None

    # Inject a simulated running job for pid
    ev = threading.Event()
    main.JOBS["j_test"] = {
        "job_id": "j_test",
        "project_id": pid,
        "status": "running",
        "_cancel_event": ev,
    }
    r_get = client.get(f"/api/projects/{pid}")
    assert r_get.status_code == 200
    assert r_get.json()["active_job_id"] == "j_test"

    # Deleting project must signal cancel on active job
    r_del = client.delete(f"/api/projects/{pid}")
    assert r_del.status_code == 200
    assert ev.is_set()
    assert client.get(f"/api/projects/{pid}").status_code == 404


def test_extract_text_txt_and_docx(client: TestClient):
    # Plain text
    r = client.post("/api/extract-text", files={"file": ("intro.txt", "第一句。\n第二句。".encode("utf-8"), "text/plain")})
    assert r.status_code == 200
    assert r.json()["text"] == "第一句。\n第二句。"

    # Valid minimal docx
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(
            "word/document.xml",
            '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            "<w:body><w:p><w:r><w:t>你好世界</w:t></w:r></w:p></w:body></w:document>",
        )
    r2 = client.post(
        "/api/extract-text",
        files={"file": ("doc.docx", buf.getvalue(), "application/vnd.openxmlformats-officedocument.wordprocessingml.document")},
    )
    assert r2.status_code == 200
    assert r2.json()["text"] == "你好世界"

    # Unsupported extension
    r3 = client.post("/api/extract-text", files={"file": ("bad.pdf", b"%PDF", "application/pdf")})
    assert r3.status_code == 400


def test_upload_asset_and_storyboard_preview(client: TestClient):
    pid = client.post("/api/projects", json={"name": "分镜测试"}).json()["id"]

    buf = io.BytesIO()
    Image.new("RGB", (320, 240), (100, 150, 200)).save(buf, format="JPEG")
    r_up = client.post(
        f"/api/projects/{pid}/assets",
        files={"files": ("scene1.jpg", buf.getvalue(), "image/jpeg")},
    )
    assert r_up.status_code == 200
    assert len(r_up.json()["assets"]) == 1

    r_sb = client.post(
        f"/api/projects/{pid}/storyboard-preview",
        json={"mode": "text", "script": "这是第一句介绍。这是第二句介绍。", "match_mode": "order"},
    )
    assert r_sb.status_code == 200
    data = r_sb.json()
    assert len(data["lines"]) == 2
    assert data["lines"][0]["text"] == "这是第一句介绍。"

    # Zero-input auto mode: infers topic from uploaded assets and generates storyboard
    r_auto = client.post(
        f"/api/projects/{pid}/storyboard-preview",
        json={"mode": "auto", "script": "", "topic": "", "match_mode": "order"},
    )
    assert r_auto.status_code == 200
    auto_data = r_auto.json()
    assert len(auto_data["lines"]) >= 1
    assert auto_data["script"]


def test_srt_cover_bgm_and_frame_preview(client: TestClient):
    # BGM list endpoint
    r_bgm = client.get("/api/bgm")
    assert r_bgm.status_code == 200
    assert isinstance(r_bgm.json().get("tracks"), list)

    pid = client.post("/api/projects", json={"name": "导出测试"}).json()["id"]
    buf = io.BytesIO()
    Image.new("RGB", (320, 240), (60, 120, 200)).save(buf, format="JPEG")
    aid = client.post(
        f"/api/projects/{pid}/assets",
        files={"files": ("shot.jpg", buf.getvalue(), "image/jpeg")},
    ).json()["assets"][0]["id"]

    # Live preview-frame by asset_id + at
    r_pf = client.get(f"/api/projects/{pid}/preview-frame?asset_id={aid}&at=0.5")
    assert r_pf.status_code == 200
    assert r_pf.headers["content-type"].startswith("image/jpeg")

    # SRT export from segments + timeline
    client.patch(
        f"/api/projects/{pid}",
        json={
            "segments": [
                {
                    "id": "seg00",
                    "text": "欢迎来到阳光大客厅。",
                    "asset_id": aid,
                    "audio_duration": 2.4,
                    "subtitle_chunks": [{"start": 0.0, "end": 2.4, "text": "欢迎来到阳光大客厅"}],
                }
            ],
            "settings": {"timeline": [{"id": "seg00", "start": 0.2, "duration": 2.7}]},
        },
    )
    r_srt = client.get(f"/api/projects/{pid}/subtitles.srt")
    assert r_srt.status_code == 200
    body = r_srt.content.decode("utf-8")
    assert "00:00:00,200 --> 00:00:02,600" in body
    assert "欢迎来到阳光大客厅" in body

    # Cover download: 404 before cover exists, 200 after cover file is created
    assert client.get(f"/api/projects/{pid}/cover").status_code == 404
    out_dir = store.project_dir(pid) / "output"
    out_dir.mkdir(exist_ok=True)
    Image.new("RGB", (320, 180), (10, 20, 30)).save(out_dir / "cover_12345.jpg")
    r_cov = client.get(f"/api/projects/{pid}/cover")
    assert r_cov.status_code == 200
    assert r_cov.headers["content-type"].startswith("image/jpeg")


