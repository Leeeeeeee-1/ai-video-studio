"""针对代码完整度审查报告中全部 P1/P2/P3 问题的专项回归测试。"""
from __future__ import annotations

import math
import struct
import wave
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from app import bgm, main, render, store
from app.models import ScriptSegment


def _make_wav(path: Path, dur: float = 0.6, sr: int = 16000) -> None:
    n = int(dur * sr)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        frames = [struct.pack("<h", int(10000 * math.sin(2 * math.pi * 440 * i / sr))) for i in range(n)]
        w.writeframes(b"".join(frames))


def _fake_synth_factory(pid: str):
    """本地快速合成假配音，避免测试依赖外部 TTS 网络。"""
    def _fake_synth(proj_id, texts, voice, rate, old_segments, force=False, on_progress=None):
        adir = store.audio_dir(proj_id)
        out = []
        for i, t in enumerate(texts):
            wp = adir / f"fake_{abs(hash(t)) % 100000}_{i}.wav"
            _make_wav(wp, dur=0.6)
            out.append(ScriptSegment(
                id=f"seg{i:02d}",
                text=t,
                audio_path=f"audio/{wp.name}",
                audio_duration=0.6,
                audio_voice=voice,
                audio_rate=rate,
                subtitle_chunks=[{"text": t, "start": 0.0, "end": 0.6}],
            ))
        return out
    return _fake_synth


class TestAuditRegressions:
    def test_p1_01_failed_rebuild_preserves_old_video_subtitles_and_timeline(self, tmp_path: Path):
        """P1-01：重新生成在渲染阶段失败时，旧视频、旧封面、旧 SRT 字幕、旧分镜与时间轴必须全部保持一致。"""
        proj = store.create_project("test-p1-01")
        try:
            img = tmp_path / "a.jpg"
            Image.new("RGB", (640, 360), (40, 100, 180)).save(img)
            a = store.probe_and_import(proj.id, img, "a.jpg")
            proj.assets = [a]
            store.save_project(proj)

            body_v1 = {
                "script_lines": [{"asset_id": a.id, "text": "春天到了，阳光正好。", "effect": "kenburns"}],
                "theme_id": "tech_dark",
                "bgm": "none",
                "quality": "fast",
                "mode": "preview",
            }
            with patch.object(main, "_synthesize_segments", side_effect=_fake_synth_factory(proj.id)):
                _, seg_defs, src, _, plan = main._auto_build_prepare(proj.id, body_v1)
                job1 = {"job_id": "j1"}
                main._run_auto_build_job(job1, proj.id, body_v1, seg_defs, src, plan)

            p_v1 = store.load_project(proj.id)
            assert p_v1.output
            assert p_v1.segments[0].text == "春天到了，阳光正好。"
            old_output = p_v1.output
            old_timeline = list(p_v1.settings.get("timeline") or [])
            assert old_timeline

            client = TestClient(main.app)
            srt_before = client.get(f"/api/projects/{proj.id}/subtitles.srt").text
            assert "春天到了" in srt_before

            # 注入渲染异常，尝试用新文案重新生成
            body_v2 = {
                "script_lines": [{"asset_id": a.id, "text": "新的文案内容，绝不能破坏旧字幕。", "effect": "zoom_in"}],
                "theme_id": "warm_story",
                "bgm": "none",
                "quality": "fast",
                "mode": "preview",
            }
            with patch.object(main, "_synthesize_segments", side_effect=_fake_synth_factory(proj.id)), \
                 patch.object(render, "render_project", side_effect=RuntimeError("simulated render failure")):
                _, seg_defs2, src2, _, plan2 = main._auto_build_prepare(proj.id, body_v2)
                with pytest.raises(RuntimeError, match="simulated render failure"):
                    main._run_auto_build_job({"job_id": "j2"}, proj.id, body_v2, seg_defs2, src2, plan2)

            # 失败后：视频、分镜、文案、时间轴、SRT 字幕必须与 v1 完全一致！
            p_after = store.load_project(proj.id)
            assert p_after.output == old_output
            assert p_after.segments[0].text == "春天到了，阳光正好。"
            assert p_after.script == "春天到了，阳光正好。"
            assert p_after.settings.get("timeline") == old_timeline
            srt_after = client.get(f"/api/projects/{proj.id}/subtitles.srt").text
            assert srt_after == srt_before
            assert "新的文案" not in srt_after
        finally:
            store.delete_project(proj.id)

    def test_p1_02_remix_all_failed_raises_and_partial_flagged(self, tmp_path: Path):
        """P1-02：混剪全部失败必须抛错进入 error 状态；部分失败必须返回 partial=True 及准确计数。"""
        proj = store.create_project("test-p1-02")
        try:
            img = tmp_path / "b.jpg"
            Image.new("RGB", (640, 360), (120, 80, 60)).save(img)
            a = store.probe_and_import(proj.id, img, "b.jpg")
            adir = store.audio_dir(proj.id)
            w = adir / "s.wav"
            _make_wav(w, dur=0.5)
            proj.assets = [a]
            proj.script = "测试混剪。"
            proj.segments = [ScriptSegment(
                id="seg00", text="测试混剪。", audio_path=f"audio/{w.name}",
                audio_duration=0.5, audio_voice=proj.voice, audio_rate=proj.voice_rate,
                asset_id=a.id,
            )]
            store.save_project(proj)

            # 1) 全部失败 → 必须抛 RuntimeError
            with patch.object(render, "render_project", side_effect=RuntimeError("boom")):
                with pytest.raises(RuntimeError, match="全部失败"):
                    render.render_variants(store.load_project(proj.id), count=2)

            # 2) 部分失败（第 0 版成功，第 1 版失败）→ partial=True
            out0 = store.project_dir(proj.id) / "output" / "final_100_v0.mp4"
            out0.parent.mkdir(parents=True, exist_ok=True)
            out0.write_bytes(b"fake-mp4-data")

            def _partial_render(*args, **kwargs):
                if kwargs.get("variant") == 0:
                    return {"output": str(out0), "duration": 1.0, "size": 13, "resolution": "640x360"}
                raise RuntimeError("variant 1 failed")

            with patch.object(render, "render_project", side_effect=_partial_render):
                res = render.render_variants(store.load_project(proj.id), count=2)
            assert res["partial"] is True
            assert res["succeeded"] == 1
            assert res["failed"] == 1
        finally:
            store.delete_project(proj.id)

    def test_p1_03_batch_seven_variants_all_downloadable(self, tmp_path: Path):
        """P1-03：单批次生成 7 个混剪版本时，不能误删本批次早先生成的 v0，全部 7 个均可 HTTP 200 下载。"""
        proj = store.create_project("test-p1-03")
        try:
            img = tmp_path / "c.jpg"
            Image.new("RGB", (640, 360), (60, 140, 90)).save(img)
            a = store.probe_and_import(proj.id, img, "c.jpg")
            adir = store.audio_dir(proj.id)
            w = adir / "s.wav"
            _make_wav(w, dur=0.5)
            proj.assets = [a]
            proj.script = "七版本测试。"
            proj.segments = [ScriptSegment(
                id="seg00", text="七版本测试。", audio_path=f"audio/{w.name}",
                audio_duration=0.5, audio_voice=proj.voice, audio_rate=proj.voice_rate,
                asset_id=a.id,
            )]
            store.save_project(proj)

            out_dir = store.project_dir(proj.id) / "output"
            out_dir.mkdir(parents=True, exist_ok=True)

            def _fast_fake_render(p, *args, **kwargs):
                v = kwargs.get("variant")
                # 验证 render_variants 传入了 prune=False
                assert kwargs.get("prune") is False
                f = out_dir / f"final_9000{v}_v{v}.mp4"
                f.write_bytes(f"mp4-variant-{v}".encode())
                return {"output": str(f), "duration": 1.0, "size": f.stat().st_size, "resolution": "640x360"}

            with patch.object(render, "render_project", side_effect=_fast_fake_render):
                res = render.render_variants(store.load_project(proj.id), count=7)

            assert res["succeeded"] == 7
            assert res["failed"] == 0
            client = TestClient(main.app)
            for v in res["variants"]:
                p = Path(v["output"])
                assert p.exists(), f"variant file was deleted: {p.name}"
                resp = client.get(f"/api/projects/{proj.id}/variants/{p.name}")
                assert resp.status_code == 200
        finally:
            store.delete_project(proj.id)

    def test_p2_01_and_p2_02_duration_and_global_transition_honored(self, tmp_path: Path):
        """P2-01 & P2-02：参考复刻的显式镜头时长（如 3.5s）与用户选择的全局转场（如 fade）均准确生效。"""
        proj = store.create_project("test-p2-01-02")
        try:
            img1 = tmp_path / "p1.jpg"
            img2 = tmp_path / "p2.jpg"
            Image.new("RGB", (640, 360), (40, 80, 140)).save(img1)
            Image.new("RGB", (640, 360), (140, 80, 40)).save(img2)
            a1 = store.probe_and_import(proj.id, img1, "p1.jpg")
            a2 = store.probe_and_import(proj.id, img2, "p2.jpg")
            proj.assets = [a1, a2]
            store.save_project(proj)

            body = {
                "script_lines": [
                    {"asset_id": a1.id, "text": "第一镜。", "duration": 3.5, "transition": "natural", "effect": "kenburns"},
                    {"asset_id": a2.id, "text": "第二镜。", "duration": 3.5, "transition": "natural", "effect": "zoom_in"},
                ],
                "transition": "fade",
                "bgm": "auto",
                "scene": "realestate",
                "quality": "fast",
                "mode": "preview",
            }
            with patch.object(main, "_synthesize_segments", side_effect=_fake_synth_factory(proj.id)):
                _, seg_defs, src, _, plan = main._auto_build_prepare(proj.id, body)
                job = {"job_id": "j_p2"}
                main._run_auto_build_job(job, proj.id, body, seg_defs, src, plan)

            saved = store.load_project(proj.id)
            # P2-01：两镜各自保留 >= 3.5s（而非被 0.6s 配音压缩到 ~1.2s）
            assert saved.segments[0].duration >= 3.5
            assert saved.segments[1].duration >= 3.5
            assert saved.output_duration >= 6.0
            # P2-02：全局转场 fade 准确生效到每个默认分镜
            assert all(s.transition == "fade" for s in saved.segments)
            # P3-01：auto 配乐不再被折叠为 random
            assert (saved.theme or {}).get("bgm") == "auto"
        finally:
            store.delete_project(proj.id)

    def test_p3_01_auto_bgm_is_deterministic_per_scene(self):
        """P3-01：auto 配乐按场景确定性选曲，区别于 random，且 /api/bgm/resolve 与渲染选曲一致。"""
        tracks = bgm.list_tracks()
        if not tracks:
            pytest.skip("no built-in bgm tracks")
        t1 = bgm.resolve_track("auto", scene="tech")
        t2 = bgm.resolve_track("auto", scene="tech")
        assert t1 is not None and t1 == t2
        client = TestClient(main.app)
        r = client.get("/api/bgm/resolve?track=auto&scene=tech")
        assert r.status_code == 200
        assert r.json()["name"] == t1.name

    def test_draft_edit_preserves_committed_output_srt_and_legacy_compat(self, tmp_path: Path):
        """编辑草稿清空分镜后，已提交成片的字幕仍可下载（含无 output_srt 的旧项目兼容）。"""
        proj = store.create_project("test-srt-snapshot")
        try:
            img = tmp_path / "s.jpg"
            Image.new("RGB", (640, 360), (50, 90, 150)).save(img)
            a = store.probe_and_import(proj.id, img, "s.jpg")
            proj.assets = [a]
            store.save_project(proj)

            body = {
                "script_lines": [{"asset_id": a.id, "text": "已发布的成片字幕。", "duration": 2.5}],
                "bgm": "none", "quality": "fast", "mode": "preview",
            }
            with patch.object(main, "_synthesize_segments", side_effect=_fake_synth_factory(proj.id)):
                _, seg_defs, src, _, plan = main._auto_build_prepare(proj.id, body)
                main._run_auto_build_job({"job_id": "j_srt"}, proj.id, body, seg_defs, src, plan)

            # 1) 新项目：修改草稿清空 segments，SRT 仍返回 200 且内容为已发布字幕
            client = TestClient(main.app)
            r_patch = client.patch(f"/api/projects/{proj.id}", json={"script": "草稿新文案，还没渲染。"})
            assert r_patch.status_code == 200
            assert store.load_project(proj.id).segments == []
            r_srt = client.get(f"/api/projects/{proj.id}/subtitles.srt")
            assert r_srt.status_code == 200
            assert "已发布的成片字幕" in r_srt.text

            # 2) 旧项目兼容：模拟旧项目有 output + segments 但没有 output_srt，首次编辑草稿时自动冻结快照
            p_legacy = store.load_project(proj.id)
            p_legacy.output_srt = ""
            p_legacy.segments = [ScriptSegment(id="seg00", text="旧版项目历史字幕。", audio_duration=1.2)]
            store.save_project(p_legacy)
            r_patch2 = client.patch(f"/api/projects/{proj.id}", json={"script": "旧项目再次编辑草稿"})
            assert r_patch2.status_code == 200
            r_srt2 = client.get(f"/api/projects/{proj.id}/subtitles.srt")
            assert r_srt2.status_code == 200
            assert "旧版项目历史字幕" in r_srt2.text
        finally:
            store.delete_project(proj.id)

    def test_single_shot_cancel_preserves_event_and_blocks_late_cancel(self, tmp_path: Path):
        """单镜头渲染不清空取消事件；提交前取消会中止，进入 committing 后迟到取消返回 409。"""
        import threading
        from app import cancel

        ev = threading.Event()
        cancel.set_event(ev)
        try:
            with cancel.scoped_event(ev):
                pass
            # 退出 scoped_event 后原事件必须仍在
            assert cancel.get_event() is ev
            ev.set()
            with pytest.raises(cancel.Cancelled):
                cancel.check()
        finally:
            cancel.set_event(None)

        # 测试 committing 状态拒绝迟到取消（HTTP 409）
        client = TestClient(main.app)
        jid = "job_commit_guard_test"
        with main.JOBS_LOCK:
            main.JOBS[jid] = {"job_id": jid, "status": "running", "committing": True}
        try:
            r = client.post(f"/api/jobs/{jid}/cancel")
            assert r.status_code == 409
        finally:
            with main.JOBS_LOCK:
                main.JOBS.pop(jid, None)

    def test_cover_extraction_failure_aborts_and_cleans_candidate(self, tmp_path: Path):
        """封面生成失败时必须抛错并清理本次候选成片，不能伪装成功。"""
        proj = store.create_project("test-cover-fail")
        try:
            img = tmp_path / "cf.jpg"
            Image.new("RGB", (640, 360), (90, 90, 90)).save(img)
            a = store.probe_and_import(proj.id, img, "cf.jpg")
            w = store.audio_dir(proj.id) / "c.wav"
            _make_wav(w, dur=0.5)
            proj.assets = [a]
            proj.theme = {"intro": False, "outro": False, "bgm": "none", "show_avatar": False}
            proj.segments = [ScriptSegment(
                id="seg00", text="测试封面失败。", audio_path=f"audio/{w.name}",
                audio_duration=0.5, audio_voice=proj.voice, audio_rate=proj.voice_rate,
                asset_id=a.id,
            )]
            store.save_project(proj)

            orig_run = render.run

            def _fail_cover_run(cmd, *args, **kwargs):
                if any("cover_" in str(x) for x in cmd):
                    class _FakeRes:
                        returncode = 1
                        stderr = "simulated cover extraction error"
                    return _FakeRes()
                return orig_run(cmd, *args, **kwargs)

            with patch.object(render, "run", side_effect=_fail_cover_run):
                with pytest.raises(RuntimeError, match="封面"):
                    render.render_project(store.load_project(proj.id), quality="fast", mode="preview")

            out_dir = store.project_dir(proj.id) / "output"
            assert not list(out_dir.glob("final_*.mp4"))
            assert store.load_project(proj.id).output is None
        finally:
            store.delete_project(proj.id)

    def test_invalid_shot_durations_rejected_with_400(self, tmp_path: Path):
        """负数、NaN、Inf、超长(>300s)及非数字镜头时长均返回 400。"""
        proj = store.create_project("test-bad-dur")
        try:
            img = tmp_path / "d.jpg"
            Image.new("RGB", (640, 360), (80, 80, 80)).save(img)
            a = store.probe_and_import(proj.id, img, "d.jpg")
            proj.assets = [a]
            store.save_project(proj)

            client = TestClient(main.app)
            for bad in (-1, 301, "abc", "nan", "inf"):
                r = client.post(f"/api/projects/{proj.id}/auto-build", json={
                    "script_lines": [{"asset_id": a.id, "text": "测试", "duration": bad}],
                })
                assert r.status_code == 400, f"expected 400 for duration={bad!r}, got {r.status_code}"
        finally:
            store.delete_project(proj.id)

    def test_remix_save_failure_marks_job_error_and_preserves_old_variants(self, tmp_path: Path):
        """混剪渲染成功但保存项目失败时，任务进入 error 且保留既有混剪记录。"""
        proj = store.create_project("test-remix-save-fail")
        try:
            img = tmp_path / "r.jpg"
            Image.new("RGB", (640, 360), (70, 120, 160)).save(img)
            a = store.probe_and_import(proj.id, img, "r.jpg")
            proj.assets = [a]
            proj.script = "混剪保存失败测试。"
            old_variants = [{"index": 0, "output": "/tmp/old_v0.mp4"}]
            proj.settings = {"variants": old_variants}
            store.save_project(proj)

            fake_out = store.project_dir(proj.id) / "output" / "final_new_v0.mp4"
            fake_out.parent.mkdir(parents=True, exist_ok=True)
            fake_out.write_bytes(b"new-variant")

            with patch.object(render, "render_variants", return_value={
                "variants": [{"index": 0, "output": str(fake_out)}],
                "succeeded": 1, "failed": 0, "partial": False,
            }), patch.object(main, "save_project", side_effect=OSError("disk full")):
                client = TestClient(main.app)
                r = client.post(f"/api/projects/{proj.id}/remix", json={"count": 1})
                assert r.status_code == 200
                jid = r.json()["job_id"]
                import time
                for _ in range(40):
                    st = client.get(f"/api/jobs/{jid}").json()
                    if st["status"] in ("done", "error", "cancelled"):
                        break
                    time.sleep(0.05)
                assert st["status"] == "error"
                assert "disk full" in (st.get("error") or "")

            # 旧混剪版本列表保持不变，且失败批次的新文件已清理
            assert store.load_project(proj.id).settings.get("variants") == old_variants
            assert not fake_out.exists()
        finally:
            store.delete_project(proj.id)

