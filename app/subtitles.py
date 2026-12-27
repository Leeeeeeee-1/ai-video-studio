"""字幕导出工具：统一生成与成片时间轴严格对齐的标准 UTF-8 SRT 字幕文本。"""
from __future__ import annotations

from . import script_gen


def fmt_srt_time(sec: float) -> str:
    ms = max(0, int(round(float(sec) * 1000)))
    h, rem = divmod(ms, 3600_000)
    m, rem = divmod(rem, 60_000)
    s, ms = divmod(rem, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def build_srt_text(segments: list, timeline: list[dict] | None = None) -> str:
    """根据分镜（ScriptSegment 或 dict）与成片时间轴生成标准 UTF-8 SRT 文本。"""
    if not segments:
        return ""
    tl_by_id = {x.get("id"): x for x in (timeline or []) if isinstance(x, dict)}
    entries: list[tuple[float, float, str]] = []
    cursor = 0.0
    for seg in segments:
        if isinstance(seg, dict):
            sid = seg.get("id")
            text = (seg.get("text") or "").strip()
            audio_dur = float(seg.get("audio_duration") or 0.0)
            chunks = seg.get("subtitle_chunks") or []
        else:
            sid = seg.id
            text = (seg.text or "").strip()
            audio_dur = float(seg.audio_duration or 0.0)
            chunks = seg.subtitle_chunks or []
        if not text:
            continue
        st = tl_by_id.get(sid)
        base_t = float(st["start"]) if st and "start" in st else cursor
        dur = float(audio_dur or (st.get("duration") if st else 0) or script_gen.estimate_duration(text))
        if chunks:
            for ch in chunks:
                ctext = str(ch.get("text") or "").strip()
                if not ctext:
                    continue
                c0 = base_t + float(ch.get("start") or 0.0)
                c1 = max(c0 + 0.15, base_t + float(ch.get("end") or dur))
                entries.append((c0, c1, ctext))
        else:
            entries.append((base_t, max(base_t + 0.3, base_t + dur), text))
        cursor = max(cursor, base_t + dur + 0.25)
    if not entries:
        return ""
    lines: list[str] = []
    for idx, (t0, t1, txt) in enumerate(entries, 1):
        lines.append(f"{idx}\n{fmt_srt_time(t0)} --> {fmt_srt_time(t1)}\n{txt}\n")
    return "\n".join(lines)
