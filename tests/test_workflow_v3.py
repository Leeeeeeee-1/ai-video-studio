"""V3 高阶短视频工作流专项验收测试（吸收《AI短视频全套工作流》六大核心能力）：
1. 本地零 API 视觉理解（describe_image_local）+ IMG_xxxx 相机命名自然语言检索与语义匹配
2. 参考帧自动生成 3D `.cube` LUT + FFmpeg `lut3d` 真实色温统一验证（暖黄夜景向冷白参考帧收敛）
3. AI 听感诊断（检测闷感低频）+ 5 档修音预设（clarity / denoise / warm / studio / raw）真实渲染验证
4. 代码动效引擎（mg:metric / mg:steps / mg:compare / mg:quote）+ 与实拍素材混排完整出片解码验证
5. 可视化审片台（Review Studio：时间戳打点 + 画面框选 bbox + 自动映射分镜 + Markdown 清单导出）
6. Suno 配乐提示词生成 + 本地文案多变体防重复
"""
from __future__ import annotations

import math
import subprocess
import wave
from pathlib import Path

import numpy as np
from fastapi.testclient import TestClient
from PIL import Image, ImageDraw

from app import audio_enhance, color_grade, config, main, matcher, motion_graphics, render, script_gen, store, themes, vision
from app.ffmpeg_utils import probe_media

FF = config.ffmpeg_exe()


def _write_wav(path: Path, samples: np.ndarray, sr: int = 16000) -> None:
    pcm = np.clip(samples * 32767.0, -32767, 32767).astype(np.int16)
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(pcm.tobytes())


def _decode_mean_rgb(video_path: Path, at_sec: float = 0.4) -> np.ndarray:
    r = subprocess.run(
        [
            FF, "-hide_banner", "-loglevel", "error",
            "-ss", f"{at_sec:.2f}", "-i", str(video_path),
            "-frames:v", "1", "-vf", "scale=32:32", "-f", "rawvideo", "-pix_fmt", "rgb24", "-",
        ],
        capture_output=True,
        timeout=30,
        check=True,
    )
    arr = np.frombuffer(r.stdout, dtype=np.uint8).reshape(32, 32, 3).astype(np.float32)
    return arr.mean(axis=(0, 1))


class TestV3VisualSemanticsAndSearch:
    def test_local_cv_visual_tagging_and_camera_filename_search(self, tmp_path: Path, monkeypatch):
        proj_root = tmp_path / "projects"
        proj_root.mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr(store, "PROJECTS_DIR", proj_root)
        monkeypatch.setattr(config, "PROJECTS_DIR", proj_root)

        # 生成两张无意义相机命名图片：IMG_9001 为蓝天草地户外，IMG_9002 为暗调科技深蓝屏
        sky_img = Image.new("RGB", (320, 240), (70, 155, 235))
        d1 = ImageDraw.Draw(sky_img)
        d1.rectangle([0, 140, 320, 240], fill=(45, 165, 65))
        p_sky = tmp_path / "IMG_9001.jpg"
        sky_img.save(p_sky, quality=92)

        tech_img = Image.new("RGB", (320, 240), (16, 26, 52))
        d2 = ImageDraw.Draw(tech_img)
        d2.rectangle([70, 60, 250, 180], fill=(28, 72, 145), outline=(80, 190, 255), width=4)
        p_tech = tmp_path / "IMG_9002.jpg"
        tech_img.save(p_tech, quality=92)

        client = TestClient(main.app)
        pid = client.post("/api/projects", json={"name": "相机素材检索"}).json()["id"]
        with open(p_sky, "rb") as f1, open(p_tech, "rb") as f2:
            r_up = client.post(
                f"/api/projects/{pid}/assets",
                files=[("files", ("IMG_9001.jpg", f1, "image/jpeg")), ("files", ("IMG_9002.jpg", f2, "image/jpeg"))],
            )
            assert r_up.status_code == 200

        # 验证上传时自动触发零密钥本地 CV 画面理解
        proj = store.load_project(pid)
        by_name = {a.name: a for a in proj.assets}
        assert "风景" in by_name["IMG_9001"].tags or "户外" in by_name["IMG_9001"].tags
        assert "科技" in by_name["IMG_9002"].tags

        # 自然语言检索（即使文件名只有 IMG_9001 / IMG_9002）
        r_s1 = client.get(f"/api/projects/{pid}/assets/search?q=蓝天户外风景").json()
        assert r_s1["results"] and r_s1["results"][0]["name"] == "IMG_9001"
        r_s2 = client.get(f"/api/projects/{pid}/assets/search?q=深色科技屏幕").json()
        assert r_s2["results"] and r_s2["results"][0]["name"] == "IMG_9002"

        # 语义匹配引擎能够按视觉描述自动配镜
        matched = matcher.match_segments(
            [
                {"id": "s1", "text": "先看户外蓝天与自然风景。", "duration": 2.5},
                {"id": "s2", "text": "接着演示深色科技软件界面。", "duration": 2.5},
            ],
            proj.assets,
        )
        assert matched[0]["asset_id"] == by_name["IMG_9001"].id
        assert matched[1]["asset_id"] == by_name["IMG_9002"].id

        # 零密钥 describe-all 自动使用 local_cv 不报错
        r_desc = client.post(f"/api/projects/{pid}/assets/describe-all", json={})
        assert r_desc.status_code == 200
        assert r_desc.json()["engine"] == "local_cv"


class TestV3AutoColorLutAndVoiceEnhance:
    def test_auto_3d_lut_shifts_warm_clip_toward_cool_daylight_reference(self, tmp_path: Path, monkeypatch):
        proj_root = tmp_path / "projects"
        proj_root.mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr(store, "PROJECTS_DIR", proj_root)
        monkeypatch.setattr(config, "PROJECTS_DIR", proj_root)

        # 参考图：偏冷白日光 (R=155, G=178, B=215)；源图：偏暖黄灯光 (R=220, G=168, B=92)
        ref_p = tmp_path / "daylight_ref.jpg"
        src_p = tmp_path / "warm_night.jpg"
        Image.new("RGB", (320, 180), (155, 178, 215)).save(ref_p, quality=95)
        Image.new("RGB", (320, 180), (220, 168, 92)).save(src_p, quality=95)

        client = TestClient(main.app)
        pid = client.post("/api/projects", json={"name": "自动LUT调色"}).json()["id"]
        with open(ref_p, "rb") as f1, open(src_p, "rb") as f2:
            r_up = client.post(
                f"/api/projects/{pid}/assets",
                files=[("files", ("daylight_ref.jpg", f1, "image/jpeg")), ("files", ("warm_night.jpg", f2, "image/jpeg"))],
            )
            assert r_up.status_code == 200
        proj = store.load_project(pid)
        ref_a, src_a = proj.assets[0], proj.assets[1]

        # 设置全片参考色调并验证 .cube LUT 可下载
        r_cm = client.post(f"/api/projects/{pid}/color-match", json={"ref_asset_id": ref_a.id, "strength": 0.85})
        assert r_cm.status_code == 200
        r_lut = client.get(f"/api/projects/{pid}/color-match/lut?src_asset_id={src_a.id}")
        assert r_lut.status_code == 200
        assert "LUT_3D_SIZE 17" in r_lut.text

        # 对比无 LUT 与套用 LUT 渲染出的实际视频帧色温（R - B 差值应大幅向参考图收敛）
        clip_raw = tmp_path / "raw.mp4"
        clip_lut = tmp_path / "lut.mp4"
        cube_p = tmp_path / "test.cube"
        cube_p.write_text(r_lut.text, encoding="utf-8")

        render._render_segment_clip(src_p, "image", 0.0, 1.0, 320, 180, 24, "none", clip_raw)
        render._render_segment_clip(src_p, "image", 0.0, 1.0, 320, 180, 24, "none", clip_lut, lut_path=cube_p)
        rgb_raw = _decode_mean_rgb(clip_raw)
        rgb_lut = _decode_mean_rgb(clip_lut)
        warmth_raw = float(rgb_raw[0] - rgb_raw[2])
        warmth_lut = float(rgb_lut[0] - rgb_lut[2])
        assert warmth_lut < warmth_raw - 40.0, f"LUT 未明显校正暖黄偏色: raw_R-B={warmth_raw:.1f}, lut_R-B={warmth_lut:.1f}"

    def test_audio_diagnosis_detects_muffled_voice_and_presets(self, tmp_path: Path):
        sr = 16000
        t = np.arange(sr * 2, dtype=np.float32) / sr
        # 纯 260Hz 低频闷声（缺少 2k-5kHz 清晰度频段）
        muffled = 0.25 * np.sin(2.0 * math.pi * 260.0 * t)
        wav_p = tmp_path / "muffled.wav"
        _write_wav(wav_p, muffled, sr=sr)

        diag = audio_enhance.diagnose_audio(wav_p)
        assert diag["ok"] is True
        assert diag["recommended_preset"] == "clarity"
        assert len(audio_enhance.list_voice_presets()) == 5
        assert "equalizer" in audio_enhance.build_voice_filter_chain("clarity")


class TestV3MotionGraphicsReviewStudioAndSuno:
    def test_code_motion_graphics_and_mixed_render_pipeline(self, tmp_path: Path, monkeypatch):
        proj_root = tmp_path / "projects"
        proj_root.mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr(store, "PROJECTS_DIR", proj_root)
        monkeypatch.setattr(config, "PROJECTS_DIR", proj_root)

        proj = store.create_project("代码动效混排测试")
        img_p = tmp_path / "real.jpg"
        Image.new("RGB", (640, 360), (40, 120, 180)).save(img_p, quality=90)
        real_a = store.probe_and_import(proj.id, img_p, "real.jpg")
        proj.assets = [real_a]

        adir = store.audio_dir(proj.id)
        w0 = adir / "m0.wav"
        w1 = adir / "m1.wav"
        t = np.arange(16000, dtype=np.float32) / 16000.0
        _write_wav(w0, 0.25 * np.sin(2 * math.pi * 440 * t))
        _write_wav(w1, 0.25 * np.sin(2 * math.pi * 520 * t))

        proj.script = "实景画质先看整体。\n效率直接提升3倍，省下90%时间。"
        proj.settings = {"voice_enhance": "clarity"}
        proj.theme = {"intro": False, "outro": False, "bgm": "none", "title_style": "none"}
        proj.segments = [
            main.ScriptSegment(
                id="s0", text="实景画质先看整体。", audio_path=store.to_rel(proj.id, w0),
                audio_duration=1.0, asset_id=real_a.id,
                subtitle_chunks=[{"text": "实景画质先看整体。", "start": 0.0, "end": 1.0}],
            ),
            main.ScriptSegment(
                id="s1", text="效率直接提升3倍，省下90%时间。", title="核心效率提升",
                audio_path=store.to_rel(proj.id, w1), audio_duration=1.0, asset_id="mg:metric",
                subtitle_chunks=[{"text": "效率直接提升3倍，省下90%时间。", "start": 0.0, "end": 1.0}],
            ),
        ]
        store.save_project(proj)

        res = render.render_project(proj, quality="fast", mode="preview")
        out_mp4 = Path(res["output"])
        assert out_mp4.exists() and out_mp4.stat().st_size > 8000
        dec = subprocess.run([FF, "-v", "error", "-i", str(out_mp4), "-f", "null", "-"], capture_output=True, text=True)
        assert dec.returncode == 0 and not dec.stderr.strip()

        # 验证其余 3 种代码动效模板也能无错渲染
        theme = themes.get_theme("tech_dark")
        for mg_id in ("mg:steps", "mg:compare", "mg:quote"):
            out_mg = tmp_path / f"{mg_id.replace(':', '_')}.mp4"
            motion_graphics.render_mg_clip(mg_id, "第一步准备素材，第二步自动编排，第三步审片出片", "AI 工作流", theme, out_mg, 0.8, 480, 270, 24)
            assert out_mg.exists() and float(probe_media(out_mg)["duration"]) >= 0.7

    def test_review_studio_notes_checklist_suno_prompt_and_script_variation(self, tmp_path: Path, monkeypatch):
        proj_root = tmp_path / "projects"
        proj_root.mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr(store, "PROJECTS_DIR", proj_root)
        monkeypatch.setattr(config, "PROJECTS_DIR", proj_root)

        client = TestClient(main.app)
        pid = client.post("/api/projects", json={"name": "审片台测试"}).json()["id"]
        # 写入模拟时间轴，验证时间戳自动映射到对应分镜
        proj = store.load_project(pid)
        proj.settings = {
            "scene": "tech",
            "timeline": [
                {"id": "seg00", "clip_start": 0.0, "duration": 2.5},
                {"id": "seg01", "clip_start": 2.5, "duration": 3.0},
            ],
        }
        store.save_project(proj)

        r_add = client.post(
            f"/api/projects/{pid}/review-notes",
            json={
                "time_sec": 3.8,
                "category": "motion",
                "bbox": {"x": 0.2, "y": 0.3, "w": 0.4, "h": 0.25},
                "comment": "这里换成数据指标代码动效卡更清晰",
            },
        )
        assert r_add.status_code == 200
        note = r_add.json()["note"]
        assert note["segment_id"] == "seg01"
        assert note["segment_index"] == 2
        assert note["bbox"]["x"] == 0.2

        r_chk = client.post(f"/api/projects/{pid}/review-notes/checklist", json={})
        assert r_chk.status_code == 200
        assert "镜 2" in r_chk.json()["markdown"]
        assert "框选区域" in r_chk.json()["markdown"]

        r_del = client.delete(f"/api/projects/{pid}/review-notes/{note['id']}")
        assert r_del.status_code == 200 and r_del.json()["notes"] == []

        # Suno 配乐提示词生成
        r_suno = client.post(f"/api/projects/{pid}/bgm/suno-prompt", json={"scene": "social", "mood": "funk dramatic"})
        assert r_suno.status_code == 200
        assert "NO vocals" in r_suno.json()["suno_prompt"]

        # 本地文案动态轮换防重复 + 素材视觉线索融合
        s_a = script_gen.local_generate("智能手表", duration=25, scene="tech", variation=0, asset_hints=["深色调屏幕演示"])
        s_b = script_gen.local_generate("智能手表", duration=25, scene="tech", variation=1, asset_hints=["深色调屏幕演示"])
        assert s_a != s_b
        assert "深色调屏幕演示" in s_a
