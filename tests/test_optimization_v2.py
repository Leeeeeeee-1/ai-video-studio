"""V2 深度优化专项验收测试：
1. 参考视频复刻：运镜反推(zoom_in/zoom_out/kenburns/none) + strict_rhythm 严格卡点 vs voice_complete 口播完整双模式真实验证
2. 真人 3D 数字人：多频段音素特征(jaw_open + lip_spread)驱动展唇/圆唇形变 + 云端接口异常无感回退 local_3d
3. 智能声学配乐与高差异度批量混剪：声学节拍特征解析 + 多版本素材轮换真实画面差异验证
4. 架构健壮性：启动自愈清理孤儿临时目录(保护正式成片) + 一站式诊断接口 + 20 镜超长分镜分块 xfade 零误差合成验证
"""
from __future__ import annotations

import math
import subprocess
import wave
from pathlib import Path
from unittest.mock import patch

import numpy as np
from fastapi.testclient import TestClient
from PIL import Image, ImageDraw

from app import avatar_3d, bgm, config, main, render, replicator, store, themes, tts
from app.ffmpeg_utils import probe_media

FF = config.ffmpeg_exe()


def _write_tone_wav(path: Path, segments_hz_dur: list[tuple[float, float]], sr: int = 24000) -> None:
    """合成多段指定频率与时长的 16-bit PCM WAV。"""
    chunks = []
    for hz, dur in segments_hz_dur:
        n = int(round(dur * sr))
        t = np.arange(n, dtype=np.float32) / sr
        if hz <= 0:
            sig = np.zeros(n, dtype=np.float32)
        else:
            sig = 0.55 * np.sin(2.0 * math.pi * hz * t)
        chunks.append(sig)
    full = np.concatenate(chunks) if chunks else np.zeros(sr // 2, dtype=np.float32)
    pcm = np.clip(full * 32767.0, -32767, 32767).astype(np.int16)
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(pcm.tobytes())


def _make_textured_frame(size: int = 160) -> np.ndarray:
    """生成带丰富空间纹理的灰度测试图，用于验证运镜反推 NCC 算法。"""
    ys, xs = np.mgrid[0:size, 0:size].astype(np.float32)
    pat = (
        128.0
        + 55.0 * np.sin(xs * 0.14) * np.cos(ys * 0.11)
        + 35.0 * np.sin((xs + ys) * 0.23)
        + 25.0 * np.cos((xs - ys * 0.7) * 0.19)
    )
    return np.clip(pat, 0, 255).astype(np.float32)


def _decode_frame_rgb(video_path: Path, at_sec: float) -> np.ndarray:
    """用 FFmpeg 解码指定时刻的一帧 32x32 RGB 均值特征。"""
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
    return np.frombuffer(r.stdout, dtype=np.uint8).reshape(32, 32, 3).astype(np.float32)


class TestPhase1StrictReplicationAndMotion:
    def test_detect_shot_motion_classifies_zoom_pan_and_static(self):
        base = _make_textured_frame(128)
        base_img = Image.fromarray(base.astype(np.uint8), mode="L")

        # 1) 静止镜头 -> none
        assert replicator.detect_shot_motion(base, base.copy(), fallback="kenburns") == "none"

        # 2) 推镜 zoom_in：尾帧是首帧中心 88% 区域放大到 128x128
        m = int(128 * 0.06)
        zoom_in_b = np.asarray(base_img.crop((m, m, 128 - m, 128 - m)).resize((128, 128), Image.BICUBIC), dtype=np.float32)
        assert replicator.detect_shot_motion(base, zoom_in_b, fallback="none") == "zoom_in"

        # 3) 拉镜 zoom_out：首帧是尾帧中心 88% 区域放大
        assert replicator.detect_shot_motion(zoom_in_b, base, fallback="none") == "zoom_out"

        # 4) 平移摇镜 kenburns：产生明显水平位移
        big = _make_textured_frame(160)
        pan_a = big[16:144, 8:136]
        pan_b = big[16:144, 20:148]
        assert replicator.detect_shot_motion(pan_a, pan_b, fallback="none") == "kenburns"

    def test_strict_rhythm_vs_voice_complete_replication_timing(self, tmp_path: Path, monkeypatch):
        proj_root = tmp_path / "projects"
        proj_root.mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr(store, "PROJECTS_DIR", proj_root)
        monkeypatch.setattr(config, "PROJECTS_DIR", proj_root)

        # 合成一段 5.00 秒双镜头竖屏参考视频（0~2s 红底，2~5s 蓝底）
        ref_mp4 = tmp_path / "ref_5s.mp4"
        subprocess.run(
            [
                FF, "-hide_banner", "-loglevel", "error", "-y",
                "-f", "lavfi", "-i", "color=c=0xCC2222:s=360x640:r=24:d=2.0",
                "-f", "lavfi", "-i", "color=c=0x2244CC:s=360x640:r=24:d=3.0",
                "-filter_complex", "[0:v][1:v]concat=n=2:v=1:a=0,format=yuv420p[v]",
                "-map", "[v]", "-c:v", "libx264", "-preset", "ultrafast", str(ref_mp4),
            ],
            check=True,
            timeout=60,
        )

        # 用户替换图片素材
        img1 = tmp_path / "u1.jpg"
        img2 = tmp_path / "u2.jpg"
        Image.new("RGB", (540, 960), (40, 170, 90)).save(img1, quality=90)
        Image.new("RGB", (540, 960), (210, 140, 40)).save(img2, quality=90)

        def _long_fake_synth(pid_arg: str, seg_texts: list[str], voice: str, rate: str, prev_segs, **kwargs):
            # 故意让每句原始 TTS 长达 3.6 秒（2 句原始总长 7.2 秒 >> 参考视频 5.0 秒）
            adir = store.audio_dir(pid_arg)
            out = []
            for idx, txt in enumerate(seg_texts):
                wav_p = adir / f"long_{idx}.wav"
                _write_tone_wav(wav_p, [(380.0 + idx * 80.0, 3.6)])
                out.append(main.ScriptSegment(
                    id=f"seg{idx:02d}",
                    text=txt,
                    audio_path=f"audio/{wav_p.name}",
                    audio_duration=3.6,
                    audio_voice=voice,
                    audio_rate=rate,
                    subtitle_chunks=[{"text": txt, "start": 0.0, "end": 3.6}],
                ))
            return out

        client = TestClient(main.app)
        p_res = client.post("/api/projects", json={"name": "复刻双模式测试"}).json()
        pid = p_res["id"]
        with open(img1, "rb") as f1, open(img2, "rb") as f2:
            r_up = client.post(
                f"/api/projects/{pid}/assets",
                files=[("files", ("u1.jpg", f1, "image/jpeg")), ("files", ("u2.jpg", f2, "image/jpeg"))],
            )
            assert r_up.status_code == 200
        with open(ref_mp4, "rb") as rf:
            r_an = client.post(f"/api/projects/{pid}/replicate/analyze", files={"file": ("ref_5s.mp4", rf, "video/mp4")})
            assert r_an.status_code == 200
            bp = r_an.json()["blueprint"]
            assert len(bp["shots"]) == 2

        # A) strict_rhythm 模式：即使原始配音 7.2s，成片也必须严格贴合参考视频 5.0s 节奏
        r_ap_strict = client.post(
            f"/api/projects/{pid}/replicate/apply",
            json={"topic": "新品手机", "timing_mode": "strict_rhythm"},
        )
        assert r_ap_strict.status_code == 200
        strict_data = r_ap_strict.json()
        assert strict_data["timing_mode"] == "strict_rhythm"

        with patch.object(main, "_synthesize_segments", side_effect=_long_fake_synth):
            body_strict = {
                "script": strict_data["script"],
                "script_lines": strict_data["lines"],
                "theme_id": strict_data["recommended"]["theme_id"],
                "timing_mode": "strict_rhythm",
                "transition": "none",
                "intro": False,
                "outro": False,
                "mode": "preview",
                "quality": "fast",
            }
            _, sd, src, _, pl = main._auto_build_prepare(pid, body_strict)
            job_strict = {"job_id": "j_strict"}
            main._run_auto_build_job(job_strict, pid, body_strict, sd, src, pl)
            res_strict = job_strict["result"]

        strict_info = probe_media(Path(res_strict["output"]))
        assert abs(float(strict_info["duration"]) - 5.0) <= 0.20, f"strict_rhythm 时长偏离: {strict_info['duration']}"

        # B) voice_complete 模式：保护完整原始语速，成片自动延长至 >= 7.2s
        with patch.object(main, "_synthesize_segments", side_effect=_long_fake_synth):
            body_vc = {**body_strict, "timing_mode": "voice_complete"}
            _, sd2, src2, _, pl2 = main._auto_build_prepare(pid, body_vc)
            job_vc = {"job_id": "j_vc"}
            main._run_auto_build_job(job_vc, pid, body_vc, sd2, src2, pl2)
            res_vc = job_vc["result"]

        vc_info = probe_media(Path(res_vc["output"]))
        assert float(vc_info["duration"]) >= 7.2, f"voice_complete 未保护完整配音: {vc_info['duration']}"


class TestPhase2VisemesAndAvatarFallback:
    def test_audio_viseme_features_and_3d_lip_shapes(self, tmp_path: Path, monkeypatch):
        monkeypatch.setattr(avatar_3d, "AVATARS_DIR", tmp_path / "avatars")
        monkeypatch.setattr(avatar_3d, "AVATARS_INDEX", tmp_path / "avatars" / "index.json")

        # 前 0.4s 为 300Hz 圆唇低频音，后 0.4s 为 2600Hz 展唇高频音
        wav_p = tmp_path / "viseme.wav"
        _write_tone_wav(wav_p, [(300.0, 0.40), (2600.0, 0.40)])
        jaw, spread = tts.audio_viseme_features(wav_p, step=0.04)
        assert len(jaw) == len(spread) and len(jaw) >= 15
        low_spread = float(np.mean(spread[2:8]))
        high_spread = float(np.mean(spread[12:18]))
        assert low_spread < 0.0, f"低频圆唇段 lip_spread 应为负值: {low_spread}"
        assert high_spread > 0.15, f"高频展唇段 lip_spread 应显著为正: {high_spread}"

        # 创建合成带五官纹理的真人测试照，验证展唇(+0.85)与拢唇(-0.85)渲染帧在口周区域存在真实像素形变
        portrait = Image.new("RGB", (320, 320), (215, 190, 172))
        d = ImageDraw.Draw(portrait)
        d.ellipse([80, 50, 240, 260], fill=(238, 196, 168), outline=(160, 115, 92), width=3)
        d.ellipse([115, 115, 140, 130], fill=(45, 35, 30))
        d.ellipse([180, 115, 205, 130], fill=(45, 35, 30))
        d.rounded_rectangle([126, 182, 194, 204], radius=8, fill=(175, 72, 74), outline=(110, 38, 40), width=3)
        photo_p = tmp_path / "person.jpg"
        portrait.save(photo_p, quality=92)

        av_info = avatar_3d.create_3d_avatar_from_photo(photo_p, name="音素测试主播")
        renderer = avatar_3d.Photo3DAvatarRenderer(av_info["id"], size=240)
        fr_round = np.asarray(renderer.render_frame(0.5, 0.75, speaking=True, lip_spread=-0.85), dtype=np.float32)
        fr_spread = np.asarray(renderer.render_frame(0.5, 0.75, speaking=True, lip_spread=0.85), dtype=np.float32)
        mouth_diff = float(np.mean(np.abs(fr_round[100:185, 65:175, :3] - fr_spread[100:185, 65:175, :3])))
        assert mouth_diff > 0.45, f"展唇与圆唇口周像素形变不足: {mouth_diff}"

    def test_cloud_avatar_provider_graceful_fallback_to_local_3d(self, tmp_path: Path, monkeypatch):
        monkeypatch.setattr(avatar_3d, "AVATARS_DIR", tmp_path / "avatars")
        monkeypatch.setattr(avatar_3d, "AVATARS_INDEX", tmp_path / "avatars" / "index.json")

        photo_p = tmp_path / "host.png"
        Image.new("RGB", (256, 256), (225, 185, 160)).save(photo_p)
        av_info = avatar_3d.create_3d_avatar_from_photo(photo_p, name="回退测试")

        work = tmp_path / "work"
        work.mkdir()
        voice_wav = work / "voice_full.wav"
        _write_tone_wav(voice_wav, [(420.0, 0.6)])
        dst_mov = work / "avatar.mov"
        theme = themes.get_theme("realestate")

        # 故意配置一个不可达的 custom_api 地址，验证渲染管线自动回退 local_3d 成功产出透明通道 ProRes 轨道
        bad_cfg = {
            "enabled": True,
            "avatar_id": av_info["id"],
            "provider": "custom_api",
            "base_url": "http://127.0.0.1:19/unreachable",
            "api_key": "fake-key",
        }
        render._make_avatar_track(
            work, dst_mov, theme, bad_cfg, [(0.0, voice_wav)],
            total_dur=0.6, FPS=15, full=False, progress=render.Progress(), window=(0.0, 0.6),
        )
        assert dst_mov.exists() and dst_mov.stat().st_size > 1000
        info = probe_media(dst_mov)
        assert info["width"] >= 220 and float(info["duration"]) >= 0.5


class TestPhase3AcousticBgmAndHighVarianceRemix:
    def test_acoustic_bgm_profile_and_resolve_api(self):
        tracks = bgm.list_tracks(with_profile=True)
        assert len(tracks) >= 3
        for tr in tracks:
            prof = tr["profile"]
            assert 0.0 <= prof["energy"] <= 1.0
            assert 0.0 <= prof["tempo_density"] <= 1.0
            assert prof["mood"] in ("upbeat", "tech", "warm", "calm")

        # 验证真实 PCM 声学特征被成功解码（非恒定 0.5 兜底值）
        tempos = {tr["profile"]["tempo_density"] for tr in tracks[:6]}
        assert len(tempos) >= 2, f"声学节拍特征未区分不同曲目: {tempos}"

        client = TestClient(main.app)
        # 科技场景默认确定性保持一致
        r_tech = client.get("/api/bgm/resolve?track=auto&scene=tech")
        assert r_tech.status_code == 200
        d_tech = r_tech.json()
        assert d_tech["name"] == bgm.resolve_track("auto", scene="tech").name
        assert "mood" in d_tech and "reason" in d_tech

        # 快切节奏(1.1s/镜)与慢镜节奏(6.0s/镜)智能匹配不同节拍密度的曲目
        r_fast = client.get("/api/bgm/resolve?track=auto&avg_shot_sec=1.1").json()
        r_slow = client.get("/api/bgm/resolve?track=auto&avg_shot_sec=6.0").json()
        assert "剪辑节奏" in r_fast["reason"]
        assert r_fast["tempo_density"] >= r_slow["tempo_density"]
        assert r_fast["name"] != r_slow["name"]

    def test_high_variance_batch_remix_rotates_assets_and_bgm(self, tmp_path: Path, monkeypatch):
        proj_root = tmp_path / "projects"
        proj_root.mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr(store, "PROJECTS_DIR", proj_root)
        monkeypatch.setattr(config, "PROJECTS_DIR", proj_root)

        proj = store.create_project("高差异混剪测试")
        colors = [((230, 30, 30), "red.jpg"), ((30, 210, 50), "green.jpg"), ((30, 60, 235), "blue.jpg")]
        for rgb, fname in colors:
            ip = tmp_path / fname
            Image.new("RGB", (640, 360), rgb).save(ip, quality=92)
            proj.assets.append(store.probe_and_import(proj.id, ip, fname))

        adir = store.audio_dir(proj.id)
        w0 = adir / "s0.wav"
        w1 = adir / "s1.wav"
        _write_tone_wav(w0, [(440.0, 0.8)])
        _write_tone_wav(w1, [(520.0, 0.8)])
        proj.script = "第一镜画面展示。\n第二镜细节特写。"
        proj.theme = {"intro": False, "outro": False, "title_style": "none"}
        proj.segments = [
            main.ScriptSegment(
                id="s0", text="第一镜画面展示。", audio_path=store.to_rel(proj.id, w0),
                audio_duration=0.8, asset_id=proj.assets[0].id,
                subtitle_chunks=[{"text": "第一镜画面展示。", "start": 0.0, "end": 0.8}],
            ),
            main.ScriptSegment(
                id="s1", text="第二镜细节特写。", audio_path=store.to_rel(proj.id, w1),
                audio_duration=0.8, asset_id=proj.assets[1].id,
                subtitle_chunks=[{"text": "第二镜细节特写。", "start": 0.0, "end": 0.8}],
            ),
        ]
        store.save_project(proj)

        res = render.render_variants(proj, count=3, quality="fast", mode="preview")
        assert res["succeeded"] == 3
        pdir = store.project_dir(proj.id)
        first_frames = [
            _decode_frame_rgb(pdir / v["output"], 0.35)
            for v in res["variants"]
        ]
        # 验证 V0 / V1 / V2 首镜主色调显著不同（R / G / B 轮换生效，绝非同画面套壳）
        diff_01 = float(np.mean(np.abs(first_frames[0] - first_frames[1])))
        diff_12 = float(np.mean(np.abs(first_frames[1] - first_frames[2])))
        diff_02 = float(np.mean(np.abs(first_frames[0] - first_frames[2])))
        assert diff_01 > 40.0 and diff_12 > 40.0 and diff_02 > 40.0, (
            f"混剪各版本首镜视觉差异不足: {diff_01:.1f}, {diff_12:.1f}, {diff_02:.1f}"
        )


class TestPhase4SelfHealingAndLongVideoChunkCompose:
    def test_startup_orphan_cleanup_preserves_outputs_and_diagnostics(self, tmp_path: Path, monkeypatch):
        proj_root = tmp_path / "projects"
        av_root = tmp_path / "avatars"
        proj_root.mkdir(parents=True, exist_ok=True)
        av_root.mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr(store, "PROJECTS_DIR", proj_root)
        monkeypatch.setattr(config, "PROJECTS_DIR", proj_root)
        monkeypatch.setattr(config, "DATA_DIR", tmp_path)

        proj = store.create_project("自愈清理测试")
        pdir = store.project_dir(proj.id)
        # 制造崩溃遗留孤儿目录与临时文件
        orphan_work = pdir / "render" / "work_v2"
        orphan_work.mkdir(parents=True, exist_ok=True)
        (orphan_work / "seg_00.mp4").write_bytes(b"temp")
        orphan_part = pdir / "output" / ".final_999.part.mp4"
        orphan_part.parent.mkdir(parents=True, exist_ok=True)
        orphan_part.write_bytes(b"partial")
        orphan_tmp = pdir / "project.12345.tmp"
        orphan_tmp.write_text("{}", encoding="utf-8")
        orphan_av = av_root / "_upload_stale.jpg"
        orphan_av.write_bytes(b"stale")

        # 正式成片文件（必须严格保护）
        real_mp4 = pdir / "output" / "final_999.mp4"
        real_mp4.write_bytes(b"valid-mp4-bytes")

        with TestClient(main.app) as client:
            r_diag = client.post("/api/settings/test", json={"target": "runtime"})
            assert r_diag.status_code == 200
            body = r_diag.json()
            assert body["ok"] is True
            assert body["checks"]["ffmpeg"] is True

        assert not orphan_work.exists()
        assert not orphan_part.exists()
        assert not orphan_tmp.exists()
        assert not orphan_av.exists()
        assert real_mp4.exists() and real_mp4.read_bytes() == b"valid-mp4-bytes"

    def test_long_video_20_shots_chunked_xfade_composition(self, tmp_path: Path, monkeypatch):
        proj_root = tmp_path / "projects"
        proj_root.mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr(store, "PROJECTS_DIR", proj_root)
        monkeypatch.setattr(config, "PROJECTS_DIR", proj_root)

        proj = store.create_project("20镜长视频分块合成测试")
        palette = [(210, 60, 60), (60, 175, 95), (65, 105, 220), (215, 155, 45)]
        for idx_c, rgb in enumerate(palette):
            ip = tmp_path / f"c_{idx_c}.jpg"
            Image.new("RGB", (480, 270), rgb).save(ip, quality=88)
            proj.assets.append(store.probe_and_import(proj.id, ip, ip.name))

        adir = store.audio_dir(proj.id)
        shared_wav = adir / "short.wav"
        _write_tone_wav(shared_wav, [(440.0, 0.45)])
        rel_wav = store.to_rel(proj.id, shared_wav)

        n_shots = 20  # > CHUNK_TRIGGER_THRESHOLD (14)，强制触发多块预合并 + 跨块 xfade
        segs = []
        lines = []
        for i in range(n_shots):
            txt = f"第{i + 1}镜实拍走位。"
            lines.append(txt)
            segs.append(
                main.ScriptSegment(
                    id=f"s{i:02d}",
                    text=txt,
                    audio_path=rel_wav,
                    audio_duration=0.45,
                    asset_id=proj.assets[i % len(proj.assets)].id,
                    effect="none",
                    transition="fade" if i > 0 else "none",
                    subtitle_chunks=[{"text": txt, "start": 0.0, "end": 0.45}],
                )
            )
        proj.script = "\n".join(lines)
        proj.segments = segs
        proj.theme = {"intro": False, "outro": False, "transition": "fade", "bgm": "none", "title_style": "none"}
        store.save_project(proj)

        res = render.render_project(proj, quality="fast", mode="preview")
        out_mp4 = Path(res["output"])
        assert out_mp4.exists() and out_mp4.stat().st_size > 10_000

        # 完整解码验证零损坏，且分块 xfade 总时长与理论时间轴完全一致
        dec = subprocess.run(
            [FF, "-v", "error", "-i", str(out_mp4), "-f", "null", "-"],
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert dec.returncode == 0 and not dec.stderr.strip(), f"解码存在错误: {dec.stderr}"
        actual_dur = float(probe_media(out_mp4)["duration"])
        assert abs(actual_dur - float(res["duration"])) <= 0.22, (
            f"20 镜分块合成时长漂移: actual={actual_dur}, expected={res['duration']}"
        )
