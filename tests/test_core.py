"""Core module unit tests for AI Video Studio."""
from __future__ import annotations

import math
import threading
import wave
from pathlib import Path

import numpy as np
import pytest
from PIL import Image

from app import (
    analyzer,
    cancel,
    matcher,
    realestate,
    render,
    script_gen,
    stock,
    store,
    themes,
    tts,
)
from app.models import Asset


def _make_sine_wav(path: Path, dur: float = 0.6, sr: int = 44100, freq: float = 440.0) -> None:
    t = np.linspace(0, dur, int(sr * dur), endpoint=False, dtype=np.float32)
    samples = (np.sin(2 * math.pi * freq * t) * 16000).astype(np.int16)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(samples.tobytes())


class TestScriptGen:
    def test_split_sentences(self):
        text = "第一句话！第二句话？\n第三句话。第四句"
        segs = script_gen.split_sentences(text)
        assert segs == ["第一句话！", "第二句话？", "第三句话。", "第四句"]

    def test_local_generate_and_estimate(self):
        s = script_gen.local_generate("智能手表", audience="数码爱好者", tone="轻松幽默", duration=25, extra="续航长达两周。")
        assert "智能手表" in s
        assert "续航长达两周。" in s
        assert script_gen.estimate_duration(s) > 5.0

    def test_parse_numbered_lines(self):
        raw = "1. 第一镜文案。\n2. 第二镜文案！\n3. 第三镜文案。"
        lines = script_gen._parse_numbered_lines(raw, 3)
        assert lines == ["第一镜文案。", "第二镜文案！", "第三镜文案。"]
        assert script_gen._parse_numbered_lines(raw, 2) is None


class TestMatcherAndRealEstate:
    def test_match_segments_prefers_matching_asset(self):
        a1 = Asset(id="a1", name="客厅实景", kind="image", path="assets/a1.jpg", tags=["室内", "客厅"])
        a2 = Asset(id="a2", name="科技代码演示", kind="video", path="assets/a2.mp4", duration=8.0, tags=["科技", "演示"])
        segs = [
            {"id": "s1", "text": "这段代码展示了人工智能算法系统的核心技术。", "duration": 3.0},
            {"id": "s2", "text": "宽敞明亮的客厅空间。", "duration": 3.0},
        ]
        matched = matcher.match_segments(segs, [a1, a2])
        assert matched[0]["asset_id"] == "a2"
        assert matched[1]["asset_id"] == "a1"

    def test_realestate_script_builder(self):
        assets = [
            Asset(id="a1", name="客厅照片", kind="image", path="assets/a1.jpg"),
            Asset(id="a2", name="主卧照片", kind="image", path="assets/a2.jpg"),
        ]
        info = {"community": "翠湖名苑", "layout": "三室两厅", "area": "120", "price": "380", "highlights": "地铁口,南北通透", "phone": "13800001111"}
        segs = realestate.build_property_script(info, assets)
        assert len(segs) == 2
        assert "翠湖名苑" in segs[0]["text"]
        assert "380万" in segs[-1]["text"]
        assert "13800001111" in segs[-1]["text"]


class TestThemesAndRenderHelpers:
    def test_theme_override_cleaning(self):
        ov = themes.clean_override({"bg": "#111", "intro": False, "watermark": "WM", "unknown": 123})
        assert ov == {"intro": False, "watermark": "WM"}
        reset = themes.reset_visual_override({"intro": False, "transition": "zoomin", "watermark": "WM"})
        assert reset == {"intro": False, "watermark": "WM"}

    def test_ass_color_with_rgba_alpha(self):
        # #000000B0 -> opacity 0xB0 (176) -> ASS alpha 255-176 = 79 (0x4F)
        assert render._ass_color("#000000B0") == "&H4F000000"
        # Explicit alpha override still works
        assert render._ass_color("#FFFFFF", 120) == "&H78FFFFFF"
        # 6-char hex defaults to opaque (0x00)
        assert render._ass_color("#2F7BFF") == "&H00FF7B2F"

    def test_effect_filter_uses_duration_and_pan(self):
        vf_in = render._effect_filter("zoom_in", 1280, 720, 30, 4.0, "tpad=stop_mode=clone:stop_duration=4.000")
        assert "on/120" in vf_in
        vf_kb = render._effect_filter("kenburns", 1280, 720, 25, 2.0, "tpad=stop_mode=clone:stop_duration=2.000")
        assert "on/50" in vf_kb
        assert "(iw-iw/zoom)*min(on/50,1.0)" in vf_kb

    def test_build_ass_contains_semi_transparent_sub_bg(self):
        th = themes.get_theme("tech_dark")
        ass = render.build_ass(th, [{"start": 0.5, "end": 2.0, "style": "Default", "text": "你好世界"}])
        assert "&H4F000000" in ass
        assert "你好世界" in ass

    def test_vectorized_audio_envelope_and_energy(self, tmp_path: Path):
        wav_path = tmp_path / "tone.wav"
        _make_sine_wav(wav_path, dur=1.0)
        env = tts.audio_envelope(wav_path, step=0.05)
        assert len(env) >= 18
        assert all(0.0 <= v <= 1.0 for v in env)
        assert max(env) == pytest.approx(1.0, abs=0.01)

        curve = analyzer.audio_energy_curve(wav_path, duration=1.0, step=0.25)
        assert len(curve) == 4
        assert max(curve) == pytest.approx(1.0, abs=0.01)


class TestSecurityAndCancel:
    def test_validate_pid_blocks_traversal(self):
        assert store.validate_pid("p_abc-123") == "p_abc-123"
        for bad in ("../etc", "a/b", "", "p space", "a" * 65):
            with pytest.raises(ValueError):
                store.validate_pid(bad)

    def test_validate_public_url_blocks_private_and_non_http(self):
        for bad in ("file:///etc/passwd", "ftp://example.com/a", "http://localhost:8000", "http://127.0.0.1/x", "http://10.0.0.1/x"):
            with pytest.raises(ValueError):
                stock._validate_public_url(bad)

    def test_cancel_event_raises_cancelled(self):
        ev = threading.Event()
        cancel.set_event(ev)
        try:
            cancel.check()
            ev.set()
            with pytest.raises(cancel.Cancelled):
                cancel.check()
        finally:
            cancel.set_event(None)


class TestEndToEndRender:
    def test_render_project_pipeline_with_synthetic_assets(self, tmp_path: Path, monkeypatch):
        # Isolate projects dir to tmp_path so repo data/ stays clean
        proj_root = tmp_path / "projects"
        proj_root.mkdir()
        monkeypatch.setattr(store, "PROJECTS_DIR", proj_root)

        proj = store.create_project("测试渲染项目")
        # Create two synthetic images
        img1 = tmp_path / "img1.jpg"
        img2 = tmp_path / "img2.jpg"
        Image.new("RGB", (640, 360), (40, 90, 160)).save(img1)
        Image.new("RGB", (640, 360), (160, 80, 40)).save(img2)
        a1 = store.probe_and_import(proj.id, img1, "img1.jpg")
        a2 = store.probe_and_import(proj.id, img2, "img2.jpg")

        # Create synthetic voice wavs so no external TTS network call is needed
        adir = store.audio_dir(proj.id)
        w1 = adir / "s1.wav"
        w2 = adir / "s2.wav"
        _make_sine_wav(w1, dur=0.6)
        _make_sine_wav(w2, dur=0.6)

        proj.assets = [a1, a2]
        proj.script = "第一句测试。\n第二句测试。"
        proj.theme = {"intro": False, "outro": False, "bgm": "none", "show_avatar": False}
        proj.segments = [
            render.ScriptSegment(
                id="seg00", text="第一句测试。", audio_path=f"audio/{w1.name}",
                audio_duration=0.6, audio_voice=proj.voice, audio_rate=proj.voice_rate,
                subtitle_chunks=[{"text": "第一句测试。", "start": 0.0, "end": 0.6}],
                asset_id=a1.id, effect="zoom_in", transition="fade",
            ),
            render.ScriptSegment(
                id="seg01", text="第二句测试。", audio_path=f"audio/{w2.name}",
                audio_duration=0.6, audio_voice=proj.voice, audio_rate=proj.voice_rate,
                subtitle_chunks=[{"text": "第二句测试。", "start": 0.0, "end": 0.6}],
                asset_id=a2.id, effect="kenburns", transition="fade",
            ),
        ]
        store.save_project(proj)

        res = render.render_project(proj, quality="fast", mode="preview", force_tts=False)
        out_file = Path(res["output"])
        assert out_file.exists()
        assert out_file.stat().st_size > 1000
        assert res["segments"] == 2
        assert res["duration"] > 1.0

    def test_blur_fill_for_mismatched_aspect_ratio(self, tmp_path: Path):
        assert render._needs_blur_fill(720, 1280, 1280, 720) is True
        assert render._needs_blur_fill(1280, 720, 720, 1280) is True
        assert render._needs_blur_fill(1024, 768, 1280, 720) is False

        portrait_img = tmp_path / "portrait.jpg"
        Image.new("RGB", (540, 960), (220, 140, 60)).save(portrait_img)
        dst = tmp_path / "out_blur.mp4"
        render._render_segment_clip(
            portrait_img, "image", 0.0, 1.5, 640, 360, 24, "kenburns", dst,
            asset_w=540, asset_h=960,
        )
        assert dst.exists() and dst.stat().st_size > 1000


class TestScenePresets:
    def test_all_four_distilled_presets_valid(self):
        from app import presets, themes
        all_p = presets.list_presets()
        ids = {p["id"] for p in all_p}
        assert ids == {"realestate", "social", "tech", "vlog"}
        for p in all_p:
            assert p["theme_id"] in themes.THEME_MAP
            assert 10 <= p["max_chars"] <= 18
            assert 0.05 <= p["bgm_volume"] <= 0.30
            assert p["intro"] is False
            assert p["director_rules"] and p["summary_hint"]

    def test_scene_specific_local_script_generation(self):
        outputs = {}
        for sc in ("realestate", "social", "tech", "vlog"):
            txt = script_gen.local_generate("极简客厅改造", duration=28, scene=sc)
            lines = [ln for ln in txt.splitlines() if ln.strip()]
            assert len(lines) >= 4
            outputs[sc] = lines[0]
        # Four scenes should produce distinct hooks
        assert len(set(outputs.values())) == 4

    def test_presets_api_and_storyboard_scene_pacing(self, tmp_path: Path):
        from fastapi.testclient import TestClient
        from app.main import app

        client = TestClient(app)
        r = client.get("/api/presets")
        assert r.status_code == 200
        assert len(r.json()["presets"]) == 4

        proj = store.create_project("test-scene-preset")
        try:
            img = tmp_path / "shot.jpg"
            Image.new("RGB", (720, 1280), (120, 160, 200)).save(img)
            a = store.probe_and_import(proj.id, img, "shot.jpg")
            proj.assets = [a]
            store.save_project(proj)

            resp = client.post(f"/api/projects/{proj.id}/storyboard-preview", json={
                "mode": "ai",
                "topic": "小户型收纳改造",
                "scene": "social",
                "duration": 28,
                "match_mode": "order",
            })
            assert resp.status_code == 200
            data = resp.json()
            assert data["scene"] == "social"
            assert len(data["lines"]) >= 4
            assert all(ln["transition"] == "none" for ln in data["lines"])
        finally:
            store.delete_project(proj.id)

    def test_script_templates_api(self):
        from fastapi.testclient import TestClient
        from app.main import app

        client = TestClient(app)
        r_all = client.get("/api/templates")
        assert r_all.status_code == 200
        tpls = r_all.json()["templates"]
        assert len(tpls) == 14
        for sc in ("realestate", "social", "tech", "vlog"):
            r_sc = client.get(f"/api/templates?scene={sc}")
            assert r_sc.status_code == 200
            sc_tpls = r_sc.json()["templates"]
            assert len(sc_tpls) >= 3
            assert all("{topic}" in t["body"] and t["name"] and t["tag"] for t in sc_tpls)

    def test_patch_settings_shallow_merge(self):
        from fastapi.testclient import TestClient
        from app.main import app

        client = TestClient(app)
        proj = store.create_project("test-settings-merge")
        try:
            proj.settings = {"property": {"community": "测试小区"}, "timeline": [{"id": "s1"}]}
            store.save_project(proj)

            r = client.patch(f"/api/projects/{proj.id}", json={"settings": {"scene": "tech"}})
            assert r.status_code == 200
            st = r.json()["settings"]
            assert st["scene"] == "tech"
            assert st["property"] == {"community": "测试小区"}
            assert st["timeline"] == [{"id": "s1"}]
        finally:
            store.delete_project(proj.id)


class TestAvatar3DAndReplicator:
    def test_photo_to_3d_avatar_api_and_stream(self, tmp_path: Path):
        from fastapi.testclient import TestClient
        from PIL import ImageDraw
        from app.avatar import AvatarStream
        from app.main import app

        # Create synthetic portrait photo (skin-tone face oval on dark studio bg)
        photo = tmp_path / "portrait.jpg"
        im = Image.new("RGB", (600, 800), (28, 36, 52))
        d = ImageDraw.Draw(im)
        d.ellipse([170, 120, 430, 440], fill=(235, 188, 160))
        d.rounded_rectangle([110, 430, 490, 790], radius=60, fill=(45, 72, 120))
        im.save(photo, "JPEG")

        client = TestClient(app)
        with open(photo, "rb") as f:
            r = client.post("/api/avatars/create", files={"file": ("portrait.jpg", f, "image/jpeg")},
                            data={"name": "测试3D顾问"})
        assert r.status_code == 200
        av = r.json()["avatar"]
        aid = av["id"]
        try:
            assert av["name"] == "测试3D顾问"
            assert av["engine"] == "local_3d"
            assert client.get(f"/api/avatars/{aid}/preview").status_code == 200
            assert client.get(f"/api/avatars/{aid}/thumb").status_code == 200
            assert any(x["id"] == aid for x in client.get("/api/avatars").json()["avatars"])

            # Verify AvatarStream renders distinct animated 3D frames driven by envelope
            stream = AvatarStream(size=240, fps=24, envelope=[0.0, 0.9] * 20, step=0.05, avatar_id=aid)
            f0 = stream.frame_at(0.0)
            f1 = stream.frame_at(0.65)
            assert f0.size == (240, 240) and f1.size == (240, 240)
            assert f0.tobytes() != f1.tobytes()
        finally:
            assert client.delete(f"/api/avatars/{aid}").status_code == 200

    def test_reference_video_analyze_and_replicate(self, tmp_path: Path):
        import subprocess
        from fastapi.testclient import TestClient
        from app.config import ffmpeg_exe
        from app.main import app

        # Build a 6-second 3-scene 9:16 reference MP4 with sharp scene cuts
        ref_mp4 = tmp_path / "ref_vertical.mp4"
        ff = ffmpeg_exe()
        subprocess.run([
            ff, "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", "color=c=0x224488:s=360x640:d=2:r=24",
            "-f", "lavfi", "-i", "color=c=0xCC6633:s=360x640:d=2:r=24",
            "-f", "lavfi", "-i", "color=c=0x228855:s=360x640:d=2:r=24",
            "-filter_complex", "[0:v][1:v][2:v]concat=n=3:v=1:a=0[v]",
            "-map", "[v]", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(ref_mp4),
        ], check=True)

        client = TestClient(app)
        proj = store.create_project("test-replicate")
        try:
            # Upload user's own replacement images
            for idx, col in enumerate([(50, 90, 150), (160, 110, 60)]):
                p = tmp_path / f"my_{idx}.jpg"
                Image.new("RGB", (720, 1280), col).save(p)
                a = store.probe_and_import(proj.id, p, p.name)
                proj.assets.append(a)
            store.save_project(proj)

            with open(ref_mp4, "rb") as f:
                r1 = client.post(f"/api/projects/{proj.id}/replicate/analyze",
                                 files={"file": ("ref_vertical.mp4", f, "video/mp4")})
            assert r1.status_code == 200
            bp = r1.json()["blueprint"]
            assert bp["aspect"] == "9:16"
            assert bp["shot_count"] >= 2
            assert bp["shots"][0]["thumb_url"]

            r2 = client.post(f"/api/projects/{proj.id}/replicate/apply", json={"topic": "高颜值小户型收纳"})
            assert r2.status_code == 200
            rep = r2.json()
            assert len(rep["lines"]) == bp["shot_count"]
            assert rep["aspect"] == "9:16"
            assert rep["script"]
        finally:
            store.delete_project(proj.id)



