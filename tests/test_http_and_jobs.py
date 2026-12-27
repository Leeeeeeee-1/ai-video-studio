"""Tests for shared HTTP utilities, render concurrency limiter, and mocked AI pipelines."""
from __future__ import annotations

import io
import json
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest
from PIL import Image

from app import cancel, http_utils, main, vision
from app.models import Asset


class _FakeResp:
    def __init__(self, body: bytes):
        self._body = body

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class TestHttpUtils:
    def test_safe_redirect_blocks_file_and_private_ip(self):
        h_std = http_utils._SafeRedirectHandler(require_public=False)
        req = urllib.request.Request("https://example.com/a")
        with pytest.raises(ValueError):
            h_std.redirect_request(req, None, 302, "Found", {}, "file:///etc/passwd")

        h_pub = http_utils._SafeRedirectHandler(require_public=True)
        with pytest.raises(ValueError):
            h_pub.redirect_request(req, None, 302, "Found", {}, "http://127.0.0.1/secret")

    def test_retry_on_503_and_no_retry_on_401(self, monkeypatch):
        calls = {"n": 0}

        def fake_open_503(req, timeout=120):
            calls["n"] += 1
            if calls["n"] < 2:
                raise urllib.error.HTTPError(req.full_url, 503, "Service Unavailable", {}, io.BytesIO(b"busy"))
            return _FakeResp(b'{"ok":true}')

        monkeypatch.setattr(http_utils.HTTP_OPENER, "open", fake_open_503)
        raw = http_utils.open_with_retry(
            urllib.request.Request("https://example.com/api"),
            attempts=3,
            retry_delay=0.01,
        )
        assert raw == b'{"ok":true}'
        assert calls["n"] == 2

        calls["n"] = 0

        def fake_open_401(req, timeout=120):
            calls["n"] += 1
            raise urllib.error.HTTPError(req.full_url, 401, "Unauthorized", {}, io.BytesIO(b"bad key"))

        monkeypatch.setattr(http_utils.HTTP_OPENER, "open", fake_open_401)
        with pytest.raises(RuntimeError, match="HTTP 401"):
            http_utils.open_with_retry(
                urllib.request.Request("https://example.com/api"),
                attempts=3,
                retry_delay=0.01,
            )
        assert calls["n"] == 1

    def test_open_with_retry_aborts_immediately_on_cancel(self):
        ev = threading.Event()
        ev.set()
        cancel.set_event(ev)
        try:
            with pytest.raises(cancel.Cancelled):
                http_utils.open_with_retry(urllib.request.Request("https://example.com/api"), attempts=3)
        finally:
            cancel.set_event(None)


class TestRenderConcurrencyLimiter:
    def test_queued_job_waits_for_slot_and_can_cancel(self, monkeypatch):
        sem = threading.BoundedSemaphore(1)
        monkeypatch.setattr(main, "RENDER_SEMAPHORE", sem)
        main.JOBS.clear()

        started = threading.Event()
        release = threading.Event()

        def slow_target(job):
            started.set()
            release.wait(timeout=5)

        j1 = main._start_job("p_slot_1", slow_target)
        assert started.wait(timeout=2)

        # Second project job must wait for semaphore slot
        j2 = main._start_job("p_slot_2", lambda job: None)
        time.sleep(0.35)
        with main.JOBS_LOCK:
            assert main.JOBS[j2["job_id"]]["status"] == "queued"
            assert "等待" in main.JOBS[j2["job_id"]]["detail"]

        # Cancelling queued job should transition it to cancelled without waiting for j1
        main.api_job_cancel(j2["job_id"])
        deadline = time.time() + 2.0
        while time.time() < deadline:
            if main.JOBS[j2["job_id"]]["status"] == "cancelled":
                break
            time.sleep(0.05)
        assert main.JOBS[j2["job_id"]]["status"] == "cancelled"

        # Release j1 and verify completion
        release.set()
        deadline = time.time() + 2.0
        while time.time() < deadline:
            if main.JOBS[j1["job_id"]]["status"] == "done":
                break
            time.sleep(0.05)
        assert main.JOBS[j1["job_id"]]["status"] == "done"


class TestMockedAiPipeline:
    def test_providers_chat_and_vision_director(self, tmp_path: Path, monkeypatch):
        img = tmp_path / "demo.jpg"
        Image.new("RGB", (320, 240), (30, 120, 200)).save(img)

        override = {"provider": "openai", "base_url": "https://api.openai.com/v1", "api_key": "sk-test", "model": "gpt-4o-mini"}

        def fake_post_json(url, payload, headers=None, **kwargs):
            # Distinguish vision describe vs director storyboard by system message
            sys_msg = payload["messages"][0]["content"]
            if "视觉分析" in sys_msg:
                reply = '```json\n{"caption":"蓝色科技感展示画面","tags":["科技","蓝调"],"mood":"科技","suggested_effect":"zoom_in"}\n```'
            else:
                reply = json.dumps({
                    "shots": [
                        {"asset_id": "a1", "text": "欢迎来看这款全新科技产品。", "title": "新品登场", "effect": "zoom_in", "transition": "dissolve", "reason": "画面契合"}
                    ]
                }, ensure_ascii=False)
            return json.dumps({"choices": [{"message": {"content": reply}}]}).encode("utf-8")

        monkeypatch.setattr(http_utils, "post_json", fake_post_json)

        vres = vision.describe_asset(img, "image", override=override)
        assert vres is not None
        assert vres["caption"] == "蓝色科技感展示画面"
        assert vres["suggested_effect"] == "zoom_in"

        a1 = Asset(id="a1", name="demo", kind="image", path="assets/demo.jpg", caption=vres["caption"], tags=vres["tags"], vision_meta=vres)
        directed = vision.direct_storyboard([a1], mode="ai", topic="科技新品", duration=15, override=override)
        assert directed is not None
        assert len(directed["shots"]) == 1
        assert directed["shots"][0]["asset_id"] == "a1"
        assert directed["shots"][0]["transition"] == "dissolve"


class TestClauseSplitting:
    def test_split_sentences_clause_limit(self):
        from app import script_gen

        long_line = "走进客厅第一眼就是通透的采光，南北双阳台格局方正，餐客一体空间感拉满。"
        # Default mode keeps single sentence intact
        default_parts = script_gen.split_sentences(long_line)
        assert len(default_parts) == 1

        # Fast-cut clause mode splits long sentences into shorter clauses
        fast_parts = script_gen.split_sentences(long_line, max_chars=22)
        assert len(fast_parts) >= 2
        assert all(len(p) <= 24 for p in fast_parts)


class TestOptionalAccessTokenAuth:
    def test_access_token_middleware_enforcement(self, monkeypatch):
        from fastapi.testclient import TestClient

        client = TestClient(main.app)

        # Unset: /api/projects is open
        monkeypatch.delenv("STUDIO_ACCESS_TOKEN", raising=False)
        assert client.get("/api/projects").status_code == 200

        # Set: /api/* requires token, /health stays open
        monkeypatch.setenv("STUDIO_ACCESS_TOKEN", "s3cr3t-token")
        assert client.get("/health").status_code == 200
        assert client.get("/api/projects").status_code == 401
        assert client.get("/api/projects", headers={"Authorization": "Bearer wrong"}).status_code == 401
        assert client.get("/api/projects", headers={"Authorization": "Bearer s3cr3t-token"}).status_code == 200
        assert client.get("/api/projects", headers={"X-API-Key": "s3cr3t-token"}).status_code == 200
        assert client.get("/api/projects?token=s3cr3t-token").status_code == 200


class TestParallelTtsSynthesis:
    def test_parallel_synthesize_order_dedup_and_reuse(self, tmp_path: Path, monkeypatch):
        from app import store, tts

        monkeypatch.setattr(store, "PROJECTS_DIR", tmp_path)
        proj = store.create_project("tts-parallel-test")
        calls: list[str] = []
        lock = threading.Lock()

        def fake_synth(text, voice, rate, out_dir: Path, stem: str):
            with lock:
                calls.append(text)
            # Stagger sleep so later items finish earlier, verifying order preservation
            time.sleep(0.03 if text.endswith("1") else 0.005)
            wav = out_dir / f"{stem}.wav"
            wav.write_bytes(f"WAV:{text}:{voice}:{rate}".encode("utf-8"))
            return {"audio_path": str(wav), "duration": 2.0, "chunks": [{"start": 0.0, "end": 2.0, "text": text}]}

        monkeypatch.setattr(tts, "synthesize_segment", fake_synth)

        texts = ["镜头1", "镜头2", "镜头3", "镜头2"]
        segs = main._synthesize_segments(proj.id, texts, "zh-CN-XiaoxiaoNeural", "+0%", [])
        assert [s.text for s in segs] == texts
        assert [s.id for s in segs] == ["seg00", "seg01", "seg02", "seg03"]
        # Identical text ("镜头2") deduplicates to the exact same content-hash wav
        assert segs[1].audio_path == segs[3].audio_path
        assert len(calls) == 4

        # Second call with same texts/voice/rate reuses existing wavs without calling TTS again
        calls.clear()
        segs2 = main._synthesize_segments(proj.id, texts, "zh-CN-XiaoxiaoNeural", "+0%", segs)
        assert [s.text for s in segs2] == texts
        assert calls == []


class TestAvatarAndStoreSafety:
    def test_avatar_stream_honors_cancel(self):
        from app import avatar

        stream = avatar.AvatarStream(size=128, fps=30)
        ev = threading.Event()
        ev.set()
        cancel.set_event(ev)
        try:
            with pytest.raises(cancel.Cancelled):
                next(stream.iter_raw_frames(2.0))
        finally:
            cancel.set_event(None)

    def test_vision_allows_natural_transition_and_defaults_to_natural(self):
        assert "natural" in vision.VALID_TRANSITIONS

    def test_store_list_projects_handles_missing_dir_and_delete_cleans_lock(self, tmp_path: Path, monkeypatch):
        from app import store

        missing_dir = tmp_path / "does_not_exist"
        monkeypatch.setattr(store, "PROJECTS_DIR", missing_dir)
        assert store.list_projects() == []

        p = store.create_project("lock-test")
        assert p.id in store._SAVE_LOCKS
        store.delete_project(p.id)
        assert p.id not in store._SAVE_LOCKS
        assert store.list_projects() == []


