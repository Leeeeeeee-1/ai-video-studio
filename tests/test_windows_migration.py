"""Verify migrated Windows remix files through the project and download APIs."""
from hashlib import sha256
from pathlib import Path, PureWindowsPath
import shutil
import subprocess
import time

from fastapi.testclient import TestClient
from PIL import Image
import pytest

from app import main, render, store
from app.models import ScriptSegment
from test_audit_regressions import _make_wav


def run_job(client, url, **options):
    response = client.post(url, json={"quality": "fast", "mode": "preview", **options})
    job_id = response.raise_for_status().json()["job_id"]
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        job = client.get(f"/api/jobs/{job_id}").raise_for_status().json()
        if job["status"] not in ("queued", "running"):
            assert job["status"] == "done", job.get("error")
            return job["result"]
        time.sleep(0.05)
    pytest.fail(f"Timed out waiting for {job_id}")


def test_windows_variants_survive_move_and_rerender(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "PROJECTS_DIR", tmp_path / "source")
    client = TestClient(main.app)
    project = store.create_project("迁移测试")
    pid = project.id
    root = f"/api/projects/{pid}"
    image = tmp_path / "source.jpg"
    Image.new("RGB", (640, 360), "orange").save(image)
    asset = store.probe_and_import(pid, image, image.name)
    project.assets = [asset]
    project.theme = {"bgm": "none", "intro": False, "outro": False}
    _make_wav(store.audio_dir(pid) / "voice.wav", sr=44100)
    project.segments = [ScriptSegment(
        id="seg00", text="迁移测试", asset_id=asset.id,
        audio_path="audio/voice.wav", audio_duration=0.6,
        audio_voice=project.voice, audio_rate=project.voice_rate,
    )]
    store.save_project(project)
    run_job(client, root + "/render")
    result = run_job(client, root + "/remix", count=10)
    assert result["succeeded"] == 10
    source = store.project_dir(pid)
    paths = [v["output"] for v in result["variants"]]
    assert len(set(paths)) == 10
    assert all(p == f"output/{Path(p).name}" for p in paths)
    baseline = {Path(p).name: sha256((source / p).read_bytes()).digest() for p in paths}
    archive = tmp_path / "backup"
    source.rename(archive)

    for mode in ("absolute", "relative"):
        destination = tmp_path / mode
        shutil.copytree(archive, destination / pid)
        monkeypatch.setattr(store, "PROJECTS_DIR", destination)
        migrated = store.load_project(pid)
        for variant in migrated.settings["variants"]:
            path = PureWindowsPath(variant["output"])
            if mode == "absolute":
                path = PureWindowsPath("D:/视频制作/data/projects") / pid / path
            variant["output"] = str(path)
        migrated.assets[0].path = str(PureWindowsPath(migrated.assets[0].path))
        migrated.segments[0].audio_path = r"audio\voice.wav"
        project_output = migrated.output
        migrated.output = str(PureWindowsPath(project_output))
        store.save_project(migrated)
        assert client.get(root).status_code == 200
        assert client.get(root + "/download").status_code == 200
        cover = destination / pid / "output" / (Path(project_output).stem.replace("final_", "cover_") + ".jpg")
        assert client.get(root + "/cover").content == cover.read_bytes()
        assert client.get(root + f"/assets/{asset.id}/file").status_code == 200
        assert store.abs_path(pid, migrated.segments[0].audio_path).is_file()
        run_job(client, root + "/render")
        assert len(client.get(root).json()["settings"]["variants"]) == 10
        for name, expected in baseline.items():
            response = client.get(root + "/variants/" + name)
            assert response.status_code == 200, (mode, name)
            assert sha256(response.content).digest() == expected
            subprocess.run(
                [render.FF, "-v", "error", "-xerror", "-i", "pipe:0",
                 "-map", "0:v:0", "-map", "0:a:0", "-f", "null", "-"],
                input=response.content, check=True, timeout=30,
            )


@pytest.mark.parametrize("prefix", ["D:\\旧项目\\output\\", "output\\", "//server/share/output/",
                                    "D:/旧项目\\output/", "output/", ""])
def test_variant_resolves_locally(tmp_path, monkeypatch, prefix):
    monkeypatch.setattr(store, "PROJECTS_DIR", tmp_path)
    pid = store.create_project().id
    name = "final_123_v0.mp4"
    assert render.resolve_variant_output(pid, prefix + name) == tmp_path / pid / "output" / name
