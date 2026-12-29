/* AI 视频生成器 —— 2 步极简工作台：素材/风格/录音克隆/零输入自动编排 → 调整确认一键出片 */
(() => {
  "use strict";
  const $ = (s, r = document) => r.querySelector(s);
  const $$ = (s, r = document) => [...r.querySelectorAll(s)];
  const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

  const state = {
    project: null,
    themes: [],
    themeId: "tech_dark",
    scene: "",
    presets: {},
    templates: [],
    activeTemplateId: "",
    showAllTemplates: false,
    avatars: [],
    avatarId: "",
    refBlueprint: null,
    voices: [],
    cloneProviders: [],
    settings: null,
    providers: [],
    stockItems: [],
    step: 1,
    orientation: "horizontal",
    scriptSource: "user",
    scriptLines: [],
    dragId: null,
    jobId: null,
    jobTimer: null,
    previewAudio: null,
    cloneAudioFile: null,
    cloneAudioUrl: null,
  };

  function playPreviewAudio(url) {
    if (state.previewAudio) {
      try { state.previewAudio.pause(); state.previewAudio.currentTime = 0; } catch (e) {}
    }
    const audio = new Audio(url);
    state.previewAudio = audio;
    audio.play().catch(() => {});
  }

  async function api(method, url, body, isForm = false) {
    const opt = { method, headers: {} };
    if (body != null) {
      if (isForm) opt.body = body;
      else { opt.headers["Content-Type"] = "application/json"; opt.body = JSON.stringify(body); }
    }
    const res = await fetch(url, opt);
    if (!res.ok) {
      let msg = `请求失败 (${res.status})`;
      try { const j = await res.json(); msg = j.detail || msg; } catch (e) {}
      throw new Error(msg);
    }
    const ct = res.headers.get("content-type") || "";
    return ct.includes("application/json") ? res.json() : res;
  }

  function toast(msg, kind = "", ms = 2600) {
    const el = $("#toast");
    el.textContent = msg; el.className = "toast " + kind; el.classList.remove("hidden");
    clearTimeout(toast._t); toast._t = setTimeout(() => el.classList.add("hidden"), ms);
  }

  function estLineSec(text) {
    const n = String(text || "").replace(/\s+/g, "").length;
    if (!n) return 0;
    return Math.max(1.8, Math.round((n * 0.25 + 0.35) * 10) / 10);
  }

  // ---------------- 步骤切换（2 步极简） ----------------
  function goStep(n) {
    state.step = Math.max(1, Math.min(2, n));
    $$(".wizard-step").forEach((s) => s.classList.toggle("hidden", s.id !== `wz-${state.step}`));
    $$(".step-chip").forEach((c) => {
      const s = Number(c.dataset.step);
      c.classList.toggle("active", s === state.step);
      c.classList.toggle("done", s < state.step);
    });
    if (state.step === 2) updateReviewSummary();
    window.scrollTo({ top: 0, behavior: "smooth" });
  }

  // ---------------- 风格预设卡片墙 ----------------
  async function loadThemes() {
    const r = await api("GET", "/api/themes");
    state.themes = r.themes || [];
    renderStyleGrid();
  }

  function renderStyleGrid() {
    const grid = $("#styleGrid");
    if (!grid || !state.themes.length) return;
    grid.innerHTML = state.themes.map((t) => {
      const active = t.id === state.themeId;
      return `<button type="button" class="style-card ${active ? "active" : ""}" data-theme="${esc(t.id)}">
        <div class="style-swatch" style="background:linear-gradient(135deg, ${esc(t.bg)}, ${esc(t.accent)}55)">
          <span class="style-swatch-bar" style="background:${esc(t.accent)}"></span>
          <span class="style-aspect">${esc(t.aspect || "16:9")}</span>
        </div>
        <div class="style-name">${esc(t.name)}</div>
        <div class="style-desc" title="${esc(t.desc || "")}">${esc(t.desc || "")}</div>
      </button>`;
    }).join("");

    const revSel = $("#reviewThemeSel");
    if (revSel) {
      revSel.innerHTML = state.themes.map((t) =>
        `<option value="${esc(t.id)}">${esc(t.name)}（${esc(t.aspect || "16:9")}）</option>`
      ).join("");
      revSel.value = state.themeId;
    }
    updateStyleBadge();
  }

  function updateStyleBadge() {
    const t = state.themes.find((x) => x.id === state.themeId) || state.themes[0];
    if (!t) return;
    state.orientation = (t.aspect === "9:16" || t.width < t.height) ? "vertical" : "horizontal";
    const badge = $("#selectedStyleBadge");
    if (badge) badge.textContent = `${t.name} · ${t.aspect || "16:9"}`;
    $$("#styleGrid .style-card").forEach((c) => c.classList.toggle("active", c.dataset.theme === t.id));
    const revSel = $("#reviewThemeSel");
    if (revSel && revSel.value !== t.id) revSel.value = t.id;
  }

  function selectTheme(tid, persist = true) {
    if (!state.themes.some((t) => t.id === tid)) return;
    state.themeId = tid;
    updateStyleBadge();
    if (persist && state.project?.id) {
      api("PATCH", `/api/projects/${state.project.id}`, { theme_id: tid }).catch(() => {});
    }
  }

  // ---------------- 项目 ----------------
  async function loadProjects(selectId) {
    const { projects } = await api("GET", "/api/projects");
    if (!projects.length) { await api("POST", "/api/projects", { name: "我的视频" }); return loadProjects(); }
    const sel = $("#projectSelect");
    sel.innerHTML = projects.map((p) => `<option value="${esc(p.id)}">${esc(p.name)}${p.output ? " ✓" : ""}</option>`).join("");
    const pid = selectId || sessionStorage.getItem("pid") || projects[0].id;
    sel.value = projects.some((p) => p.id === pid) ? pid : projects[0].id;
    await openProject(sel.value);
  }

  async function openProject(pid) {
    clearTimeout(draftTimer);
    draftTimer = null;
    clearTimeout(state.jobTimer);
    state.jobTimer = null;
    state.jobId = null;
    $("#btnCancelJob").classList.add("hidden");
    $("#progressBox").classList.add("hidden");
    const genBtn = $("#btnGenerate");
    if (genBtn) { genBtn.disabled = false; genBtn.textContent = "✅ 确认方案，立即生成视频"; }

    state.project = await api("GET", `/api/projects/${pid}`);
    sessionStorage.setItem("pid", pid);
    $("#projectSelect").value = pid;
    const p = state.project;
    const rt = p.theme_resolved || {};
    $("#fScript").value = p.script || "";
    $("#fTopic").value = p.topic || "";
    $("#fTitle").value = (p.theme || {}).intro_title || p.topic || "";
    $("#fSubtitle").value = (p.theme || {}).intro_sub || (p.theme || {}).watermark || "";
    state.scriptSource = p.ai_script_source || "user";

    state.themeId = (p.theme_id && state.themes.some((t) => t.id === p.theme_id))
      ? p.theme_id
      : (state.themes[0]?.id || "tech_dark");
    updateStyleBadge();

    state.scene = (p.settings || {}).scene || "";
    state.activeTemplateId = "";
    state.showAllTemplates = false;
    $$("#scenePresets .preset-chip").forEach((b) => b.classList.toggle("active", b.dataset.preset === state.scene));
    renderSceneHint();
    renderScriptTemplates();

    // 若项目未指定自定义音色且存在克隆音色，优先选中第一个克隆音色
    const cloned = state.voices.filter((v) => v.cloned);
    const savedVoice = p.voice || "";
    const defaultVoice = (!savedVoice || savedVoice === "zh-CN-XiaoxiaoNeural") && cloned.length
      ? cloned[0].id
      : (savedVoice || "zh-CN-XiaoxiaoNeural");
    if (state.voices.some((v) => v.id === defaultVoice)) {
      $("#fVoice").value = defaultVoice;
      syncReviewVoice();
    }
    setSelectIfValid($("#fVoiceRate"), p.voice_rate || "+0%", "+0%");
    $("#fAvatar").checked = (p.avatar || {}).enabled === true;
    if ($("#fAvatarFullscreen")) $("#fAvatarFullscreen").checked = (p.avatar || {}).fullscreen === true;
    state.avatarId = (p.avatar || {}).avatar_id || "";
    state.refBlueprint = (p.settings || {}).reference || null;
    state.assetSearchIds = null;
    if ($("#assetSearchInput")) $("#assetSearchInput").value = "";
    state.reviewNotes = (p.settings || {}).review_notes || [];
    state.reviewBox = null;
    setSelectIfValid($("#refTimingMode"), (p.settings || {}).timing_mode || "strict_rhythm", "strict_rhythm");
    setSelectIfValid($("#fVoiceEnhance"), (p.settings || {}).voice_enhance || "studio", "studio");
    renderAvatars3d();
    renderRefBlueprint();
    $("#fIntroOutro").checked = (p.theme || {}).intro === true;
    const transSel = $("#fTransition");
    if (transSel && (p.theme || {}).transition) {
      const tv = p.theme.transition;
      if ([...transSel.options].some((o) => o.value === tv)) transSel.value = tv;
    }

    const savedGlobalTrans = (p.theme || {}).transition || "natural";
    const byId = Object.fromEntries((p.assets || []).map((a) => [a.id, a]));
    state.scriptLines = (p.segments || [])
      .filter((s) => s.asset_id && s.text && (byId[s.asset_id] || String(s.asset_id).startsWith("mg:")))
      .map((s) => {
        const isMg = String(s.asset_id).startsWith("mg:");
        const a = byId[s.asset_id] || { name: s.asset_id, kind: "mg", thumb_url: null };
        const segTr = s.transition || "";
        return {
          asset_id: s.asset_id, asset_start: Number(s.asset_start || 0),
          duration: Number(s.target_duration || 0),
          target_duration: Number(s.target_duration || 0),
          text: s.text, title: s.title || "",
          effect: s.effect || (isMg ? "none" : "kenburns"),
          transition: (!segTr || segTr === savedGlobalTrans) ? "" : segTr,
          reason: s.match_reason || "",
          asset_name: a.name || "", kind: a.kind || "image",
          thumb_url: a.thumb_url || null,
        };
      });
    renderScriptLines();
    renderAssets();
    renderResult();
    renderReviewNotes();
    renderClonedPills();
    renderBgmOptions();

    // 若刷新页面时该项目仍有运行中的渲染任务，自动恢复到步骤 2 进度轮询
    if (p.active_job_id) {
      goStep(2);
      state.jobId = p.active_job_id;
      if (genBtn) { genBtn.disabled = true; genBtn.textContent = "正在生成中…"; }
      $("#progressBox").classList.remove("hidden");
      $("#btnCancelJob").classList.remove("hidden");
      pollJob(pid, p.active_job_id, 1, $("#fQuality")?.value || "standard");
    }
  }

  // ---------------- 素材（上传与拖拽排序） ----------------
  function visualAssets() {
    return (state.project?.assets || []).filter((a) => a.kind === "image" || a.kind === "video");
  }

  function renderAssets() {
    const grid = $("#assetGrid");
    const allAssets = visualAssets();
    const filterIds = state.assetSearchIds;
    const assets = filterIds ? allAssets.filter((a) => filterIds.has(a.id)) : allAssets;
    const colorRefId = (state.project?.settings || {}).color_ref_asset_id || "";
    $("#assetCount").textContent = filterIds ? `命中 ${assets.length} / ${allAssets.length} 个素材` : `${allAssets.length} 个素材`;
    $("#assetEmpty").classList.toggle("hidden", assets.length > 0);
    grid.innerHTML = assets.map((a, i) => {
      const meta = a.kind === "video" ? `视频 · ${Number(a.duration || 0).toFixed(1)}s` : "图片";
      const cap = a.caption ? `<div class="asset-ai-desc" title="${esc(a.caption)}">👁 ${esc(a.caption)}</div>` : "";
      const isRef = colorRefId && colorRefId === a.id;
      return `<div class="asset-card" draggable="true" data-id="${esc(a.id)}">
        <div class="asset-drag" title="拖动调整顺序">⋮⋮</div>
        ${a.thumb_url ? `<img src="${esc(a.thumb_url)}?t=${a.created_at}" loading="lazy" alt="" draggable="false">` : ""}
        <div class="asset-order">${i + 1}</div>
        <button class="asset-del" data-del="${esc(a.id)}" title="删除">✕</button>
        <div class="asset-foot">
          <div class="asset-caption" title="${esc(a.name)}">${esc(a.name)} · <span class="muted">${meta}</span></div>
          ${cap}
          <button type="button" class="asset-lut-btn${isRef ? " active" : ""}" data-color-ref="${esc(a.id)}" title="以该素材为色彩基准，渲染时自动生成 3D LUT 统一全片色温">${isRef ? "🎨 全片参考色调 ✓" : "🎨 设为参考色调"}</button>
        </div>
      </div>`;
    }).join("");
  }

  function persistOrder() {
    const pid = state.project?.id;
    const ids = $$("#assetGrid .asset-card").map((c) => c.dataset.id);
    if (!pid || !ids.length) return;
    const byId = Object.fromEntries((state.project.assets || []).map((a) => [a.id, a]));
    const ordered = ids.map((id) => byId[id]).filter(Boolean);
    const rest = (state.project.assets || []).filter((a) => !ids.includes(a.id));
    state.project.assets = ordered.concat(rest);
    api("POST", `/api/projects/${pid}/assets/reorder`, { ids })
      .catch((e) => toast("保存排序失败：" + e.message, "err"));
  }

  async function uploadFiles(fileList) {
    const pid = state.project?.id;
    if (!pid) return;
    const files = [...fileList].filter((f) => f.type.startsWith("image/") || f.type.startsWith("video/") || /\.(jpg|jpeg|png|webp|heic|heif|mp4|mov|mkv)$/i.test(f.name));
    if (!files.length) return toast("请选择图片或视频文件", "err");
    const box = $("#uploadProgress"), bar = box.querySelector(".up-bar"), txt = box.querySelector("span");
    box.classList.remove("hidden");
    let done = 0, failed = [];
    for (const f of files) {
      if (state.project?.id !== pid) break;
      txt.textContent = `正在上传：${f.name}（${done + 1}/${files.length}）`;
      bar.style.width = `${(done / files.length) * 100}%`;
      const fd = new FormData(); fd.append("files", f);
      try {
        const r = await api("POST", `/api/projects/${pid}/assets`, fd, true);
        if (r && Array.isArray(r.failed)) r.failed.forEach((x) => failed.push(x.name || f.name));
      } catch (e) { failed.push(f.name); }
      done++; bar.style.width = `${(done / files.length) * 100}%`;
    }
    txt.textContent = "上传完成";
    setTimeout(() => box.classList.add("hidden"), 500);
    if (state.project?.id !== pid) return;
    state.project = await api("GET", `/api/projects/${pid}`);
    if (state.project?.id !== pid) return;
    renderAssets();
    const total = visualAssets().length;
    toast(failed.length ? `已添加，但有 ${failed.length} 个失败：${failed[0]}` : `已添加 ${files.length} 个，共 ${total} 个素材`, failed.length ? "err" : "ok", 3500);
  }

  async function describeAllAssets() {
    const pid = state.project?.id;
    if (!pid) return;
    if (!visualAssets().length) return toast("请先上传图片或视频素材", "err");
    const btn = $("#btnDescribeAll");
    btn.disabled = true; btn.textContent = "🔍 识别中…";
    try {
      const r = await api("POST", `/api/projects/${pid}/assets/describe-all`, { force: false });
      if (state.project?.id !== pid) return;
      state.project = await api("GET", `/api/projects/${pid}`);
      if (state.project?.id !== pid) return;
      renderAssets();
      toast(r.described ? `已识别 ${r.described} 个素材的画面内容` : "所有素材均已识别完成", "ok", 3000);
    } catch (e) { toast(e.message, "err", 5000); }
    finally { btn.disabled = false; btn.textContent = "🔍 AI 识别画面"; }
  }

  // ---------------- 在线空镜 ----------------
  async function searchStock() {
    const q = $("#stockQuery").value.trim();
    if (!q) return toast("请输入搜索关键词", "err");
    const btn = $("#btnStockSearch"); btn.disabled = true; btn.textContent = "搜索中…";
    try {
      const r = await api("GET", `/api/stock/search?q=${encodeURIComponent(q)}&orientation=${state.orientation === "vertical" ? "portrait" : "landscape"}`);
      state.stockItems = r.items || [];
      const grid = $("#stockGrid");
      if (!state.stockItems.length) { grid.innerHTML = `<div class="muted">没有找到结果</div>`; return; }
      grid.innerHTML = state.stockItems.map((it, i) => `<div class="stock-item">
        <div class="stock-thumb">
          ${it.thumb ? `<img src="${esc(it.thumb)}" loading="lazy" alt="">` : ""}
          <span>${Number(it.duration || 0).toFixed(0)}s</span>
        </div>
        <div class="stock-meta">${esc(it.provider)} · ${it.width || "?"}×${it.height || "?"}</div>
        <button class="btn ghost stock-add" data-add="${i}">＋ 加入素材</button>
      </div>`).join("");
    } catch (e) { toast(e.message, "err", 5000); }
    finally { btn.disabled = false; btn.textContent = "搜索"; }
  }

  async function addStockItem(i) {
    const it = state.stockItems[i];
    const pid = state.project?.id;
    if (!it || !pid) return;
    toast("正在下载并分析素材…");
    try {
      await api("POST", `/api/projects/${pid}/stock/add`, { items: [it] });
      if (state.project?.id !== pid) return;
      state.project = await api("GET", `/api/projects/${pid}`);
      if (state.project?.id !== pid) return;
      renderAssets();
      toast("已加入素材库", "ok");
    } catch (e) { toast(e.message, "err", 5000); }
  }

  // ---------------- 导入文字 / 草稿保存 / 试听音色 ----------------
  async function loadScriptFile(file) {
    if (!file) return;
    if (/\.docx$/i.test(file.name)) {
      const fd = new FormData();
      fd.append("file", file);
      try {
        toast("正在解析 Word 文档…");
        const r = await api("POST", "/api/extract-text", fd, true);
        $("#fScript").value = (r.text || "").trim();
        state.scriptSource = "user";
        toast(`已读取文档：${file.name}`, "ok");
        saveScriptDraft();
      } catch (e) { toast(e.message, "err", 4000); }
      return;
    }
    const reader = new FileReader();
    reader.onload = () => {
      $("#fScript").value = String(reader.result || "").trim();
      state.scriptSource = "user";
      toast(`已读取文字文件：${file.name}`, "ok");
      saveScriptDraft();
    };
    reader.onerror = () => toast("读取文件失败", "err");
    reader.readAsText(file, "utf-8");
  }

  let draftTimer = null;
  function saveScriptDraft() {
    const pid = state.project?.id;
    if (!pid) return;
    clearTimeout(draftTimer);
    draftTimer = setTimeout(() => {
      api("PATCH", `/api/projects/${pid}`, {
        script: $("#fScript").value,
        topic: $("#fTopic").value.trim(),
        voice: $("#fVoice").value,
        voice_rate: $("#fVoiceRate")?.value || "+0%",
        theme_id: state.themeId,
      }).catch(() => {});
    }, 600);
  }

  async function previewVoiceText(sampleText, btnEl, idleLabel) {
    const pid = state.project?.id;
    if (!pid) return;
    const voice = $("#fVoice").value;
    const rate = $("#fVoiceRate")?.value || "+0%";
    const sample = String(sampleText || "").trim().slice(0, 60) || "你好，欢迎观看本期视频介绍。";
    if (btnEl) { btnEl.disabled = true; btnEl.textContent = "合成中…"; }
    try {
      const r = await api("POST", `/api/projects/${pid}/preview/voice`, { text: sample, voice, rate });
      playPreviewAudio(r.audio_url);
      toast(`正在播放试听（${Number(r.duration || 0).toFixed(1)}s）`, "ok", 2200);
    } catch (e) { toast("试听失败：" + e.message, "err", 5000); }
    finally { if (btnEl) { btnEl.disabled = false; btnEl.textContent = idleLabel; } }
  }

  // ---------------- 自动编排分镜 & 进入调整确认 ----------------
  async function previewStoryboard(autoStartGenerate = false) {
    const pid = state.project?.id;
    if (!pid) return;
    if (!visualAssets().length) return toast("请先上传至少一张图片或视频素材", "err");

    const script = $("#fScript").value.trim();
    const topic = $("#fTopic").value.trim();
    const triggerBtn = autoStartGenerate ? $("#btnAutoBuildDirect") : $("#btnGoReview");
    const origText = triggerBtn.textContent;
    triggerBtn.disabled = true;
    triggerBtn.textContent = autoStartGenerate ? "⚡ 正在自动编排并出片…" : "✨ 正在智能编排分镜…";

    try {
      const r = await api("POST", `/api/projects/${pid}/storyboard-preview`, {
        mode: script ? "text" : "auto",
        script,
        script_source: state.scriptSource,
        topic,
        scene: state.scene,
        tone: $("#fTone")?.value.trim() || "专业、自然、有感染力",
        duration: Number($("#fDuration")?.value || 30),
        match_mode: $("#fMatchMode")?.value || "ai_director",
      });
      if (state.project?.id !== pid) return;
      if (r.script && !script) $("#fScript").value = r.script;
      state.scriptSource = r.script_source || "local";
      state.scriptLines = r.lines || [];
      renderScriptLines();
      const hint = r.directed_by_ai ? "· 已由 AI 导演识别画面并智能编排 ✨"
        : r.script_source === "llm" ? "· 已由 AI 自动生成 ✨"
        : r.script_source === "local" ? "· 已按素材自动生成方案"
        : "· 已按你的文字自动拆镜";
      $("#scriptSourceHint").textContent = hint;
      api("GET", `/api/projects/${pid}`).then((p) => {
        if (state.project?.id === pid) { state.project = p; renderAssets(); }
      }).catch(() => {});
      goStep(2);
      if (autoStartGenerate) {
        await generate();
      }
    } catch (e) { toast(e.message, "err", 5000); }
    finally {
      triggerBtn.disabled = false;
      triggerBtn.textContent = origText;
    }
  }

  // ---------------- 步骤 2：调整与确认 ----------------
  function updateReviewSummary() {
    const valid = state.scriptLines.filter((x) => (x.text || "").trim());
    const totalSec = valid.reduce((acc, x) => acc + estLineSec(x.text), 0);
    const sc = $("#reviewShotCount"), td = $("#reviewTotalDur");
    if (sc) sc.textContent = `${valid.length} 镜`;
    if (td) td.textContent = `约 ${Math.round(totalSec)} 秒`;
    syncReviewVoice();
    updateStyleBadge();
  }

  function syncReviewVoice() {
    const fv = $("#fVoice"), rv = $("#reviewVoiceSel");
    if (!fv || !rv) return;
    if (rv.innerHTML !== fv.innerHTML) rv.innerHTML = fv.innerHTML;
    if (fv.value) rv.value = fv.value;
  }

  const MG_SHOT_OPTS = [
    ["mg:metric", "📊 代码动效 · 数据指标卡"],
    ["mg:steps", "🔀 代码动效 · 步骤流程图"],
    ["mg:compare", "⚖️ 代码动效 · 双栏对比卡"],
    ["mg:quote", "✨ 代码动效 · 高亮金句卡"],
  ];

  function renderScriptLines() {
    const box = $("#scriptLines");
    if (!box) return;
    const assets = visualAssets();
    const effOpts = [["kenburns", "平移"], ["zoom_in", "推进"], ["zoom_out", "拉远"], ["none", "静止"]];
    const total = state.scriptLines.length;
    box.innerHTML = state.scriptLines.map((ln, i) => {
      const realOpts = assets.map((a, idx) =>
        `<option value="${esc(a.id)}" ${a.id === ln.asset_id ? "selected" : ""}>${idx + 1}. ${esc(a.name)}</option>`
      ).join("");
      const mgOpts = MG_SHOT_OPTS.map(([val, label]) =>
        `<option value="${val}" ${val === ln.asset_id ? "selected" : ""}>${label}</option>`
      ).join("");
      const opts = `<optgroup label="实拍素材">${realOpts}</optgroup><optgroup label="代码动效镜头（禁PPT）">${mgOpts}</optgroup>`;
      const eopts = effOpts.map(([val, label]) =>
        `<option value="${val}" ${(ln.effect || "kenburns") === val ? "selected" : ""}>运镜：${label}</option>`
      ).join("");
      const dur = Math.max(estLineSec(ln.text), Number(ln.target_duration || ln.duration || 0));
      const isMg = String(ln.asset_id || "").startsWith("mg:");
      const curAsset = assets.find((a) => a.id === ln.asset_id);
      const isVideo = curAsset && curAsset.kind === "video";
      const maxStart = isVideo ? Math.max(0, Math.floor((Number(curAsset.duration || 0) - 0.5) * 10) / 10) : 0;
      const startHtml = isVideo
        ? `<label class="sl-start-wrap" title="从该视频的第几秒开始切入（总长 ${Number(curAsset.duration || 0).toFixed(1)}s）">入点<input type="number" class="sl-start-input" data-i="${i}" min="0" max="${maxStart}" step="0.5" value="${Number(ln.asset_start || 0).toFixed(1)}">s</label>`
        : "";
      return `<div class="script-line" data-i="${i}">
        <div class="sl-thumb">
          ${ln.thumb_url ? `<img src="${esc(ln.thumb_url)}" alt="">` : (isMg ? `<div style="display:flex;align-items:center;justify-content:center;height:100%;font-size:12px;color:#f5d89e;background:#161d2f">MG 动效</div>` : "")}
          <span class="sl-room">镜 ${i + 1}</span>
        </div>
        <div class="sl-main">
          <div class="sl-head">
            <div class="sl-head-left">
              <select class="sl-asset-sel" data-i="${i}">${opts}</select>
              <select class="sl-effect-sel" data-i="${i}">${eopts}</select>
              ${startHtml}
              <input class="sl-title-input" data-i="${i}" value="${esc(ln.title || "")}" placeholder="短标题(可选)">
              <span class="sl-dur">~${dur.toFixed(1)}s</span>
              ${ln.reason ? `<span class="sl-reason">${esc(ln.reason)}</span>` : ""}
            </div>
            <div class="sl-actions">
              <button type="button" class="sl-act-btn" data-preview-line="${i}" title="试听本句配音">🔊</button>
              <button type="button" class="sl-act-btn" data-move-up="${i}" title="上移" ${i === 0 ? "disabled" : ""}>↑</button>
              <button type="button" class="sl-act-btn" data-move-down="${i}" title="下移" ${i === total - 1 ? "disabled" : ""}>↓</button>
              <button type="button" class="sl-act-btn del" data-del-line="${i}" title="删除此镜">✕</button>
            </div>
          </div>
          <textarea class="sl-text" data-i="${i}" rows="2" placeholder="这镜的口播文案（留空则不出镜）">${esc(ln.text || "")}</textarea>
        </div>
      </div>`;
    }).join("");
    updateReviewSummary();
  }

  function addNewShot() {
    const assets = visualAssets();
    if (!assets.length) return toast("请先上传素材", "err");
    const a = assets[state.scriptLines.length % assets.length];
    state.scriptLines.push({
      asset_id: a.id, asset_start: 0.0, text: "这里补充一句新的口播介绍。",
      title: "", effect: "kenburns", transition: "natural", reason: "手动新增",
      asset_name: a.name, kind: a.kind, thumb_url: a.thumb_url || null,
    });
    renderScriptLines();
    const lastTa = $$("#scriptLines .sl-text").pop();
    if (lastTa) { lastTa.focus(); lastTa.select(); }
  }

  // ---------------- 生成视频 ----------------
  async function generate() {
    const pid = state.project?.id;
    if (!pid) return;
    if (!visualAssets().length) { goStep(1); return toast("请先上传图片或视频素材", "err"); }
    const lines = $$("#scriptLines .script-line").map((el, i) => ({
      asset_id: ($(".sl-asset-sel", el) || {}).value || state.scriptLines[i]?.asset_id,
      asset_start: Number(($(".sl-start-input", el) || {}).value ?? state.scriptLines[i]?.asset_start ?? 0) || 0,
      duration: Number(state.scriptLines[i]?.duration || 0) || 0,
      effect: ($(".sl-effect-sel", el) || {}).value || state.scriptLines[i]?.effect || "kenburns",
      transition: state.scriptLines[i]?.transition || "",
      text: ($(".sl-text", el) || {}).value?.trim() || "",
      title: ($(".sl-title-input", el) || {}).value?.trim() || "",
    })).filter((x) => x.text && x.asset_id);
    if (!lines.length) {
      return toast("至少保留一句口播文案", "err");
    }

    const btn = $("#btnGenerate");
    btn.disabled = true; btn.textContent = "正在生成中…";
    $("#progressBox").classList.remove("hidden");
    $("#btnCancelJob").classList.remove("hidden");
    $("#progressFill").style.width = "1%";
    $("#progressStage").textContent = "准备生成…"; $("#progressPct").textContent = "0%"; $("#progressDetail").textContent = "";
    try {
      const bgmChoice = $("#fBgm").value;
      const quality = $("#fQuality").value;
      const introOutro = $("#fIntroOutro").checked;
      const title = $("#fTitle")?.value.trim() || $("#fTopic").value.trim() || state.project.name || "精彩呈现";
      const subtitle = $("#fSubtitle")?.value.trim() || "";
      const r = await api("POST", `/api/projects/${pid}/auto-build`, {
        script_lines: lines,
        script_source: state.scriptSource,
        scene: state.scene,
        theme_id: state.themeId,
        orientation: state.orientation,
        voice: $("#fVoice").value,
        voice_rate: $("#fVoiceRate")?.value || "+0%",
        voice_enhance: $("#fVoiceEnhance")?.value || "studio",
        avatar: $("#fAvatar").checked,
        avatar_id: state.avatarId,
        avatar_fullscreen: Boolean($("#fAvatarFullscreen")?.checked),
        intro: introOutro,
        outro: introOutro,
        quality,
        mode: "full",
        title,
        subtitle,
        watermark: subtitle,
        transition: $("#fTransition").value,
        bgm: bgmChoice,
      });
      if (state.project?.id !== pid) return;
      state.jobId = r.job_id;
      pollJob(pid, r.job_id, Number($("#fVariants").value || 1), quality);
    } catch (e) {
      if (state.project?.id !== pid) return;
      btn.disabled = false; btn.textContent = "✅ 确认方案，立即生成视频";
      $("#btnCancelJob").classList.add("hidden");
      $("#progressStage").textContent = "生成失败"; $("#progressDetail").textContent = e.message;
      toast(e.message, "err", 5000);
    }
  }

  function pollJob(pid, jobId, variants = 1, quality = "standard") {
    clearTimeout(state.jobTimer);
    let remixStarted = false;
    async function tick() {
      if (state.project?.id !== pid || state.jobId !== jobId) return;
      try {
        const job = await api("GET", `/api/jobs/${jobId}`);
        if (state.project?.id !== pid || state.jobId !== jobId) return;
        const pct = Math.round((job.progress || 0) * 100);
        $("#progressFill").style.width = `${Math.max(1, pct)}%`;
        $("#progressStage").textContent = job.stage || "";
        $("#progressPct").textContent = `${pct}%`;
        $("#progressDetail").textContent = job.detail || "";
        if (job.status === "cancelled") {
          state.jobId = null;
          $("#btnCancelJob").classList.add("hidden");
          const btn = $("#btnGenerate"); btn.disabled = false; btn.textContent = "✅ 确认方案，立即生成视频";
          $("#progressStage").textContent = "已取消";
          toast("已取消生成", "", 2500);
          return;
        }
        if (job.status === "done") {
          state.jobId = null;
          $("#btnCancelJob").classList.add("hidden");
          if (variants > 1 && !remixStarted) {
            remixStarted = true;
            try {
              const r = await api("POST", `/api/projects/${pid}/remix`, { count: variants, quality, mode: "full" });
              if (state.project?.id !== pid) return;
              state.jobId = r.job_id;
              $("#btnCancelJob").classList.remove("hidden");
              pollRemix(pid, r.job_id);
              return;
            } catch (e) { toast("混剪失败：" + e.message, "err"); }
          }
          finishGenerate(pid);
          return;
        }
        if (job.status === "error") {
          state.jobId = null;
          $("#btnCancelJob").classList.add("hidden");
          const btn = $("#btnGenerate"); btn.disabled = false; btn.textContent = "✅ 确认方案，立即生成视频";
          $("#progressStage").textContent = "生成失败";
          $("#progressDetail").textContent = job.error || "";
          toast("生成失败：" + (job.error || "未知错误"), "err", 6000);
          return;
        }
        state.jobTimer = setTimeout(tick, 700);
      } catch (e) {
        state.jobId = null;
        $("#btnCancelJob").classList.add("hidden");
        const btn = $("#btnGenerate"); btn.disabled = false; btn.textContent = "✅ 确认方案，立即生成视频";
        toast("任务查询失败：" + e.message, "err");
      }
    }
    state.jobTimer = setTimeout(tick, 700);
  }

  function pollRemix(pid, jobId) {
    clearTimeout(state.jobTimer);
    async function tick() {
      if (state.project?.id !== pid || state.jobId !== jobId) return;
      try {
        const job = await api("GET", `/api/jobs/${jobId}`);
        if (state.project?.id !== pid || state.jobId !== jobId) return;
        const pct = Math.round((job.progress || 0) * 100);
        $("#progressFill").style.width = `${Math.max(1, pct)}%`;
        $("#progressStage").textContent = job.stage || "混剪中";
        $("#progressPct").textContent = `${pct}%`;
        $("#progressDetail").textContent = job.detail || "";
        if (job.status === "cancelled") {
          state.jobId = null;
          $("#btnCancelJob").classList.add("hidden");
          const btn = $("#btnGenerate"); btn.disabled = false; btn.textContent = "✅ 确认方案，立即生成视频";
          $("#progressStage").textContent = "已取消混剪";
          toast("已取消混剪", "", 2500);
          return;
        }
        if (job.status === "done") {
          state.jobId = null;
          $("#btnCancelJob").classList.add("hidden");
          const res = job.result || {};
          const variants = res.variants || [];
          const okCount = variants.filter((v) => v && v.output).length;
          if (!okCount) {
            const btn = $("#btnGenerate"); btn.disabled = false; btn.textContent = "✅ 确认方案，立即生成视频";
            $("#progressStage").textContent = "混剪失败";
            toast("混剪全部失败，未产出可用版本", "err", 6000);
            return;
          }
          await finishGenerate(pid, {
            variants,
            partial: Boolean(res.partial),
            succeeded: okCount,
            failed: variants.length - okCount,
          });
          return;
        }
        if (job.status === "error") {
          state.jobId = null;
          $("#btnCancelJob").classList.add("hidden");
          const btn = $("#btnGenerate"); btn.disabled = false; btn.textContent = "✅ 确认方案，立即生成视频";
          $("#progressStage").textContent = "混剪失败";
          $("#progressDetail").textContent = job.error || "未知错误";
          toast("混剪失败：" + (job.error || "未知错误"), "err", 6000);
          return;
        }
        state.jobTimer = setTimeout(tick, 700);
      } catch (e) {
        state.jobId = null;
        $("#btnCancelJob").classList.add("hidden");
        const btn = $("#btnGenerate"); btn.disabled = false; btn.textContent = "✅ 确认方案，立即生成视频";
        $("#progressStage").textContent = "查询状态失败";
        toast(e.message, "err");
      }
    }
    state.jobTimer = setTimeout(tick, 700);
  }

  async function finishGenerate(pid, remixInfo = null) {
    if (state.project?.id !== pid) return;
    const btn = $("#btnGenerate"); btn.disabled = false; btn.textContent = "✅ 确认方案，立即生成视频";
    $("#progressStage").textContent = remixInfo?.partial ? "⚠ 部分混剪完成" : "✓ 生成完成";
    // P2-03：始终以服务端最新项目状态为准，绝不把上一次内存里的旧 variants 恢复到新成片
    const updated = await api("GET", `/api/projects/${pid}`);
    if (state.project?.id !== pid) return;
    state.project = updated;
    if (remixInfo && Array.isArray(remixInfo.variants)) {
      state.project.settings = { ...(state.project.settings || {}), variants: remixInfo.variants };
    }
    renderAssets(); renderResult();
    $("#resultCard").scrollIntoView({ behavior: "smooth", block: "start" });
    if (remixInfo?.partial) {
      toast(`混剪部分完成：成功 ${remixInfo.succeeded} 版，失败 ${remixInfo.failed} 版`, "err", 4500);
    } else {
      toast("视频已生成", "ok", 3200);
    }
  }

  function renderResult() {
    const p = state.project;
    const card = $("#resultCard");
    if (!p || !p.output) { card.classList.add("hidden"); return; }
    card.classList.remove("hidden");
    const v = $("#resultVideo");
    v.src = `/api/projects/${p.id}/output?v=${p.version || 0}`;
    const rt = p.theme_resolved || {};
    const vertical = rt.aspect === "9:16" || rt.width < rt.height;
    $(".video-wrap").classList.toggle("vertical", vertical);
    $("#btnDownload").href = `/api/projects/${p.id}/download`;
    const srtBtn = $("#btnDownloadSrt");
    if (srtBtn) srtBtn.href = `/api/projects/${p.id}/subtitles.srt`;
    const covBtn = $("#btnDownloadCover");
    if (covBtn) covBtn.href = `/api/projects/${p.id}/cover?v=${p.version || 0}`;
    const segs = p.segments || [];
    const themeObj = state.themes.find((t) => t.id === p.theme_id);
    const styleLabel = themeObj ? ` · ${themeObj.name}` : "";
    $("#resultMeta").textContent = `时长 ${p.output_duration || 0} 秒 · ${segs.length} 个镜头 · ${rt.aspect || (vertical ? "9:16" : "16:9")}${styleLabel}${p.version ? ` · 第 ${p.version} 版` : ""}`;
    const vl = $("#variantList");
    const variants = (p.settings || {}).variants || [];
    if (variants.length) {
      vl.classList.remove("hidden");
      vl.innerHTML = variants.map((x) => `<div class="variant-item">
        <span>版本 ${Number(x.index) + 1}${x.error ? "（失败）" : ""}</span>
        ${x.error ? `<span class="muted">${esc(x.error)}</span>` : `<a class="btn ghost" href="/api/projects/${p.id}/variants/${encodeURIComponent((x.output || "").split(/[\\/]/).pop())}" download>⬇ 下载</a>`}
      </div>`).join("");
    } else { vl.classList.add("hidden"); vl.innerHTML = ""; }
  }

  // ---------------- BGM 列表、试听与自定义上传 ----------------
  async function loadBgmTracks() {
    try {
      const r = await api("GET", "/api/bgm");
      state.bgmTracks = r.tracks || [];
      renderBgmOptions();
    } catch (e) { state.bgmTracks = []; }
  }

  function renderBgmOptions(selectVal = "") {
    const sel = $("#fBgm");
    if (!sel) return;
    const saved = selectVal || (state.project?.theme || {}).bgm || sel.value || "auto";
    const tracks = state.bgmTracks || [];
    const isCustom = saved && !["auto", "none", "random"].includes(saved) && !tracks.some((t) => t.name === saved);
    let html = `<option value="auto">自动配乐</option><option value="none">不要音乐</option><option value="random">随机内置</option>`;
    if (isCustom) {
      html += `<optgroup label="★ 已上传自定义音乐"><option value="${esc(saved)}">🎵 ${esc(saved.split("/").pop())}</option></optgroup>`;
    }
    if (tracks.length) {
      html += `<optgroup label="内置曲库（${tracks.length} 首）">` +
        tracks.map((t) => `<option value="${esc(t.name)}">♪ ${esc(t.name.replace(/\.mp3$/i, ""))}</option>`).join("") +
        `</optgroup>`;
    }
    sel.innerHTML = html;
    if ([...sel.options].some((o) => o.value === saved)) sel.value = saved;
  }

  async function previewBgm() {
    const val = $("#fBgm")?.value || "auto";
    if (val === "none") return toast("当前选择了「不要音乐」", "");
    const btn = $("#btnPreviewBgm");
    if (state.previewAudio && !state.previewAudio.paused && btn.dataset.playing === "1") {
      try { state.previewAudio.pause(); state.previewAudio.currentTime = 0; } catch (e) {}
      btn.dataset.playing = "0";
      btn.textContent = "▶ 试听BGM";
      return;
    }
    let url = "";
    const tracks = state.bgmTracks || [];
    if (val === "auto") {
      try {
        const r = await api("GET", `/api/bgm/resolve?track=auto&scene=${encodeURIComponent(state.scene || "")}`);
        url = r.url || "";
      } catch (e) {
        if (tracks.length) url = tracks[0].url;
      }
    } else if (val === "random") {
      if (!tracks.length) return toast("暂无内置 BGM 可试听", "err");
      url = tracks[Math.floor(Math.random() * tracks.length)].url;
    } else if (tracks.some((t) => t.name === val)) {
      url = `/api/bgm/${encodeURIComponent(val)}`;
    } else if (state.project?.id) {
      url = `/api/projects/${state.project.id}/bgm/${encodeURIComponent(val.split("/").pop())}`;
    }
    if (!url) return toast("未找到可试听的音乐文件", "err");
    playPreviewAudio(url);
    btn.dataset.playing = "1";
    btn.textContent = "■ 停止BGM";
    if (state.previewAudio) {
      state.previewAudio.onended = () => { btn.dataset.playing = "0"; btn.textContent = "▶ 试听BGM"; };
    }
  }

  async function uploadCustomBgm(file) {
    const pid = state.project?.id;
    if (!pid || !file) return;
    toast(`正在上传背景音乐：${file.name}…`);
    try {
      const fd = new FormData();
      fd.append("file", file);
      const r = await api("POST", `/api/projects/${pid}/bgm`, fd, true);
      state.project.theme = { ...(state.project.theme || {}), bgm: r.bgm };
      renderBgmOptions(r.bgm);
      toast(`已设为本项目背景音乐：${r.name}`, "ok", 3000);
    } catch (e) { toast("上传 BGM 失败：" + e.message, "err", 5000); }
  }

  // ---------------- 音色列表 & 主流程内联录音克隆 ----------------
  async function refreshVoices(selectVoiceId = "") {
    const vo = await api("GET", "/api/voices");
    state.voices = vo.voices || [];
    state.cloneProviders = vo.clone_providers || [];
    const sel = $("#fVoice");
    const cur = selectVoiceId || sel.value;
    const builtin = state.voices.filter((v) => !v.cloned);
    const cloned = state.voices.filter((v) => v.cloned);
    const zhEdge = builtin.filter((v) => v.id.startsWith("zh-"));
    const mimo = builtin.filter((v) => v.id.startsWith("mimo:"));
    const other = builtin.filter((v) => !v.id.startsWith("zh-") && !v.id.startsWith("mimo:"));
    const opt = (v) => `<option value="${esc(v.id)}">${esc(v.name)}${v.cloned ? " ★克隆" : "（" + (v.gender === "female" ? "女声" : "男声") + "）"} · ${esc(v.desc || "")}</option>`;
    sel.innerHTML = (cloned.length ? `<optgroup label="★ 我的克隆音色">${cloned.map(opt).join("")}</optgroup>` : "")
      + `<optgroup label="中文神经语音（免费）">${zhEdge.map(opt).join("")}</optgroup>`
      + (mimo.length ? `<optgroup label="小米 MiMo 音色">${mimo.map(opt).join("")}</optgroup>` : "")
      + (other.length ? `<optgroup label="英文 / 离线系统语音">${other.map(opt).join("")}</optgroup>` : "");
    if (cur && state.voices.some((v) => v.id === cur)) sel.value = cur;
    syncReviewVoice();

    const cp = $("#inlineCloneProvider");
    if (cp) {
      const prev = cp.value;
      cp.innerHTML = state.cloneProviders.map((p) => `<option value="${esc(p.id)}">${esc(p.name)}</option>`).join("");
      if (prev && state.cloneProviders.some((p) => p.id === prev)) cp.value = prev;
    }
    syncInlineCloneKeyHint();
    renderClonedPills();
  }

  function renderClonedPills() {
    const box = $("#inlineClonedPills");
    if (!box) return;
    const cloned = state.voices.filter((v) => v.cloned);
    if (!cloned.length) { box.classList.add("hidden"); box.innerHTML = ""; return; }
    box.classList.remove("hidden");
    const cur = $("#fVoice")?.value;
    box.innerHTML = cloned.map((v) => `<span class="clone-pill ${v.id === cur ? "active" : ""}">
      <button type="button" data-use-clone="${esc(v.id)}">★ ${esc(v.name)}</button>
      <button type="button" data-del-clone="${esc(v.id)}" title="删除">✕</button>
    </span>`).join("");
  }

  function syncInlineCloneKeyHint() {
    const prov = $("#inlineCloneProvider")?.value || "fish";
    const hint = $("#inlineCloneKeyHint");
    const input = $("#inlineCloneKey");
    if (!hint || !input) return;
    const s = state.settings || {};
    const kmap = { elevenlabs: s.tts?.elevenlabs_key, fish: s.tts?.fish_key, mimo: s.tts?.mimo_key };
    const configured = Boolean(kmap[prov]);
    hint.textContent = configured ? "（已配置）" : "（未配置）";
    input.placeholder = configured ? "已保存 Key，留空即可复用" : `请输入 ${prov} 的 API Key`;
  }

  function setInlineCloneFile(file, sourceDesc = "") {
    if (!file) return;
    state.cloneAudioFile = file;
    if (state.cloneAudioUrl) URL.revokeObjectURL(state.cloneAudioUrl);
    state.cloneAudioUrl = URL.createObjectURL(file);
    $("#cloneFileLabel").textContent = `🎵 已选择：${file.name}（${Math.max(1, Math.round(file.size / 1024))} KB）`;
    $("#btnPlayRecorded").classList.remove("hidden");
    if (sourceDesc) $("#inlineRecordHint").textContent = sourceDesc;
  }

  let recorder = null, recChunks = [], recTimer = null;
  async function toggleInlineRecord() {
    const btn = $("#btnInlineRecord"), hint = $("#inlineRecordHint");
    if (recorder && recorder.state === "recording") {
      recorder.stop();
      return;
    }
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
      return toast("当前浏览器不支持麦克风录音，请直接点击左侧上传录音文件", "err");
    }
    try {
      const stream = await navigator.mediaDevices.getUserMedia({ audio: { echoCancellation: true, noiseSuppression: true } });
      recChunks = [];
      recorder = new MediaRecorder(stream);
      recorder.ondataavailable = (e) => { if (e.data && e.data.size) recChunks.push(e.data); };
      recorder.onstop = () => {
        stream.getTracks().forEach((t) => t.stop());
        clearInterval(recTimer);
        btn.textContent = "● 现场录音";
        const blob = new Blob(recChunks, { type: recorder.mimeType || "audio/webm" });
        const file = new File([blob], "现场录音.webm", { type: blob.type });
        setInlineCloneFile(file, `✓ 录音完成（${Math.max(1, Math.round(blob.size / 1024))} KB），可先试听原声，确认后点「上传并克隆音色」`);
        recorder = null;
      };
      recorder.start();
      btn.textContent = "■ 停止录音";
      let sec = 0;
      hint.textContent = "正在录音…请用自然语气说 10~30 秒";
      recTimer = setInterval(() => { sec++; hint.textContent = `正在录音… ${sec} 秒（建议 10~30 秒后点停止）`; }, 1000);
    } catch (e) {
      toast("无法访问麦克风：" + (e.message || e), "err", 4000);
    }
  }

  async function submitInlineClone() {
    const f = state.cloneAudioFile || $("#inlineCloneFile").files[0];
    if (!f) return toast("请先上传一段录音文件，或点「现场录音」录制人声", "err");
    const out = $("#inlineCloneResult"); out.textContent = "正在上传并克隆音色…";
    const btn = $("#btnInlineCloneSubmit"); btn.disabled = true;
    try {
      const prov = $("#inlineCloneProvider").value || "fish";
      const cloneKey = ($("#inlineCloneKey")?.value || "").trim();
      if (cloneKey && cloneKey !== "***") {
        const keyField = { elevenlabs: "elevenlabs_key", mimo: "mimo_key", fish: "fish_key" }[prov];
        if (keyField) {
          await api("POST", "/api/settings", { tts: { [keyField]: cloneKey } });
          state.settings = await api("GET", "/api/settings");
        }
      }
      const fd = new FormData();
      fd.append("file", f);
      fd.append("name", $("#inlineCloneName").value.trim() || "我的声音");
      fd.append("provider", prov);
      fd.append("text", $("#inlineCloneText").value.trim());
      const r = await api("POST", "/api/voices/clone", fd, true);
      out.textContent = `✓ 克隆成功：${r.voice.name}`;
      await refreshVoices(r.voice.id);
      saveScriptDraft();
      $("#inlineClonePanel").classList.add("hidden");
      toast(`已克隆并自动选用「${r.voice.name}」`, "ok", 4000);
    } catch (e) { out.textContent = "✗ " + e.message; }
    finally { btn.disabled = false; }
  }

  // ---------------- 高级设置弹窗 ----------------
  async function loadSettingsQuietly() {
    try { state.settings = await api("GET", "/api/settings"); syncInlineCloneKeyHint(); } catch (e) {}
  }

  async function openSettings() {
    try {
      const s = await api("GET", "/api/settings");
      state.settings = s;
      state.providers = s.llm_providers || [];
      const sel = $("#setLlmProvider");
      sel.innerHTML = state.providers.map((p) => `<option value="${esc(p.id)}">${esc(p.name)}${p.needs_key ? "" : "（无需 Key）"}</option>`).join("");
      sel.value = s.llm?.provider || "custom";
      applyProviderPreset(false);
      $("#setLlmModel").value = s.llm?.model || "";
      $("#setLlmUrl").value = s.llm?.base_url || "";
      $("#setLlmKey").value = s.llm?.api_key || "";
      $("#setVisionEnabled").checked = s.vision?.enabled !== false;
      $("#setVisionModel").value = s.vision?.model || "";
      $("#setVisionUrl").value = s.vision?.base_url || "";
      $("#setVisionKey").value = s.vision?.api_key || "";
      $("#setTtsEngine").value = s.tts?.engine || "edge";
      $("#setAzureRegion").value = s.tts?.azure_region || "";
      $("#setAzureKey").value = s.tts?.azure_key || "";
      $("#setMinimaxKey").value = s.tts?.minimax_key || "";
      $("#setElevenKey").value = s.tts?.elevenlabs_key || "";
      $("#setSiliconKey").value = s.tts?.siliconflow_key || "";
      $("#setFishKey").value = s.tts?.fish_key || "";
      $("#setMimoKey").value = s.tts?.mimo_key || "";
      $("#setTtsUrl").value = s.tts?.openai_base_url || "";
      $("#setTtsKey").value = s.tts?.openai_api_key || "";
      $("#setTtsModel").value = s.tts?.openai_model || "tts-1";
      $("#setPexelsKey").value = s.stock?.pexels_key || "";
      $("#setPixabayKey").value = s.stock?.pixabay_key || "";
      $("#setBgmAuto").checked = !!(s.bgm && s.bgm.auto);
      $("#setBgmVolume").value = (s.bgm && s.bgm.volume) || 0.15;
      const st = s.engine_status || {};
      $("#bgmCountHint").textContent = `内置 ${st.bgm_count || 0} 首`;
      $("#engineStatus").innerHTML = `
        <span><i class="dot ${st.llm_configured ? "ok" : "warn"}"></i>AI 文案 ${st.llm_configured ? "已配置" : "未配置（用本地模板）"}</span>
        <span><i class="dot ${st.vision_configured ? "ok" : "warn"}"></i>视觉识别 ${st.vision_configured ? "已配置" : "未配置（可选）"}</span>
        <span><i class="dot ok"></i>配音：${esc(st.tts_engine || "edge")}</span>
        <span><i class="dot ${st.stock_configured ? "ok" : "warn"}"></i>在线素材 ${st.stock_configured ? "已配置" : "未配置（可选）"}</span>`;
      $("#llmTestResult").textContent = ""; $("#ttsTestResult").textContent = "";
      $("#settingsModal").classList.remove("hidden");
    } catch (e) { toast(e.message, "err"); }
  }

  function applyProviderPreset(fillUrl = true) {
    const p = state.providers.find((x) => x.id === $("#setLlmProvider").value);
    if (!p) return;
    if (fillUrl) $("#setLlmUrl").value = p.base_url || "";
    $("#llmModelList").innerHTML = (p.models || []).map((m) => `<option value="${esc(m)}"></option>`).join("");
    const vlist = $("#visionModelList");
    if (vlist) vlist.innerHTML = (p.vision_models || []).map((m) => `<option value="${esc(m)}"></option>`).join("");
    if (fillUrl && p.models && p.models.length) $("#setLlmModel").value = p.models[0];
  }

  function settingsPayload() {
    return {
      llm: { provider: $("#setLlmProvider").value, base_url: $("#setLlmUrl").value.trim(), api_key: $("#setLlmKey").value, model: $("#setLlmModel").value.trim() },
      vision: {
        enabled: $("#setVisionEnabled").checked,
        model: $("#setVisionModel").value.trim(),
        base_url: $("#setVisionUrl").value.trim(),
        api_key: $("#setVisionKey").value,
      },
      tts: {
        engine: $("#setTtsEngine").value, azure_region: $("#setAzureRegion").value.trim(), azure_key: $("#setAzureKey").value,
        minimax_key: $("#setMinimaxKey").value, elevenlabs_key: $("#setElevenKey").value, siliconflow_key: $("#setSiliconKey").value,
        fish_key: $("#setFishKey").value, mimo_key: $("#setMimoKey").value,
        openai_base_url: $("#setTtsUrl").value.trim(), openai_api_key: $("#setTtsKey").value,
        openai_model: $("#setTtsModel").value.trim(),
      },
      stock: { pexels_key: $("#setPexelsKey").value, pixabay_key: $("#setPixabayKey").value },
      bgm: { auto: $("#setBgmAuto").checked, volume: parseFloat($("#setBgmVolume").value) || 0.15 },
    };
  }

  async function saveSettings() {
    try {
      await api("POST", "/api/settings", settingsPayload());
      state.settings = await api("GET", "/api/settings");
      syncInlineCloneKeyHint();
      $("#settingsModal").classList.add("hidden");
      toast("设置已保存", "ok");
    } catch (e) { toast(e.message, "err"); }
  }

  async function testLlm() {
    const out = $("#llmTestResult"); out.textContent = "测试中…";
    try {
      const r = await api("POST", "/api/settings/test-llm", settingsPayload().llm);
      out.textContent = r.ok ? `✓ 连接成功：${r.reply}` : `✗ ${r.error}`;
    } catch (e) { out.textContent = "✗ " + e.message; }
  }

  async function testTts() {
    const out = $("#ttsTestResult"); out.textContent = "合成中…";
    try {
      const payload = settingsPayload();
      const r = await api("POST", "/api/settings/test-tts", {
        text: "您好，这是配音测试。",
        engine: $("#setTtsEngine").value,
        voice: $("#fVoice").value,
        rate: $("#fVoiceRate")?.value || "+0%",
        tts: payload.tts,
      });
      if (r.ok) { playPreviewAudio(r.audio_url); out.textContent = `✓ 成功（${r.duration.toFixed(1)}s）`; }
      else out.textContent = "✗ " + r.error;
    } catch (e) { out.textContent = "✗ " + e.message; }
  }

  // ---------------- 事件绑定 ----------------
  function bind() {
    // 顶部项目管理
    $("#projectSelect").addEventListener("change", (e) => openProject(e.target.value));
    $("#btnNewProject").addEventListener("click", async () => {
      const name = prompt("给新项目起个名字", "新视频项目");
      if (!name) return;
      const p = await api("POST", "/api/projects", { name });
      await loadProjects(p.id);
      goStep(1);
      toast("已创建新项目", "ok");
    });
    $("#btnRenameProject").addEventListener("click", async () => {
      if (!state.project) return;
      const name = prompt("重命名项目", state.project.name || "");
      if (!name || !name.trim()) return;
      await api("PATCH", `/api/projects/${state.project.id}`, { name: name.trim() });
      await loadProjects(state.project.id);
      toast("已重命名", "ok");
    });
    $("#btnDeleteProject").addEventListener("click", async () => {
      if (!state.project) return;
      if (!confirm(`确定删除项目「${state.project.name}」及其全部素材和成片？`)) return;
      await api("DELETE", `/api/projects/${state.project.id}`);
      sessionStorage.removeItem("pid");
      await loadProjects();
      goStep(1);
      toast("已删除项目", "ok");
    });

    // 设置弹窗
    $("#btnSettings").addEventListener("click", openSettings);
    $("#btnCloseSettings").addEventListener("click", () => $("#settingsModal").classList.add("hidden"));
    $("#btnCancelSettings").addEventListener("click", () => $("#settingsModal").classList.add("hidden"));
    $("#settingsModal").addEventListener("click", (e) => { if (e.target === $("#settingsModal")) $("#settingsModal").classList.add("hidden"); });
    document.addEventListener("keydown", (e) => { if (e.key === "Escape") $("#settingsModal").classList.add("hidden"); });
    $("#btnSaveSettings").addEventListener("click", saveSettings);
    $("#btnTestLlm").addEventListener("click", testLlm);
    $("#btnTestTts").addEventListener("click", testTts);
    $("#setLlmProvider").addEventListener("change", () => applyProviderPreset(true));

    // 素材上传 & 拖拽排序
    $("#btnDescribeAll").addEventListener("click", describeAllAssets);
    const dz = $("#dropzone"), fi = $("#fileInput");
    dz.addEventListener("click", () => fi.click());
    fi.addEventListener("change", () => { uploadFiles(fi.files); fi.value = ""; });
    dz.addEventListener("dragover", (e) => { e.preventDefault(); dz.classList.add("drag"); });
    dz.addEventListener("dragleave", () => dz.classList.remove("drag"));
    dz.addEventListener("drop", (e) => { e.preventDefault(); dz.classList.remove("drag"); uploadFiles(e.dataTransfer.files); });

    const grid = $("#assetGrid");
    grid.addEventListener("click", async (e) => {
      const del = e.target.closest("[data-del]");
      if (!del) return;
      if (!confirm("删除这个素材？")) return;
      await api("DELETE", `/api/projects/${state.project.id}/assets/${del.dataset.del}`);
      state.project = await api("GET", `/api/projects/${state.project.id}`);
      renderAssets();
      toast("已删除", "ok");
    });
    grid.addEventListener("dragstart", (e) => {
      const card = e.target.closest(".asset-card");
      if (!card) return;
      state.dragId = card.dataset.id;
      card.classList.add("dragging");
      e.dataTransfer.effectAllowed = "move";
    });
    grid.addEventListener("dragend", () => {
      state.dragId = null;
      $$(".asset-card", grid).forEach((c) => c.classList.remove("dragging", "drag-over"));
      $$(".asset-order", grid).forEach((el, i) => { el.textContent = i + 1; });
      persistOrder();
    });
    grid.addEventListener("dragover", (e) => {
      e.preventDefault();
      const over = e.target.closest(".asset-card");
      if (!over || over.dataset.id === state.dragId) return;
      $$(".asset-card", grid).forEach((c) => c.classList.toggle("drag-over", c === over));
      const dragging = grid.querySelector(".asset-card.dragging");
      if (!dragging) return;
      const rect = over.getBoundingClientRect();
      grid.insertBefore(dragging, e.clientX < rect.left + rect.width / 2 ? over : over.nextSibling);
    });
    grid.addEventListener("drop", (e) => { e.preventDefault(); });

    // 在线空镜
    $("#btnStockSearch").addEventListener("click", searchStock);
    $("#stockQuery").addEventListener("keydown", (e) => { if (e.key === "Enter") searchStock(); });
    $("#stockGrid").addEventListener("click", (e) => {
      const b = e.target.closest("[data-add]");
      if (b) addStockItem(Number(b.dataset.add));
    });

    // 风格选择（步骤 1 卡片墙 & 步骤 2 摘要条同步）
    $("#styleGrid").addEventListener("click", (e) => {
      const card = e.target.closest("[data-theme]");
      if (card) selectTheme(card.dataset.theme, true);
    });
    $("#reviewThemeSel").addEventListener("change", (e) => selectTheme(e.target.value, true));

    // 配音与内联录音克隆
    $("#fVoice").addEventListener("change", () => { syncReviewVoice(); renderClonedPills(); saveScriptDraft(); });
    $("#reviewVoiceSel").addEventListener("change", (e) => {
      $("#fVoice").value = e.target.value;
      renderClonedPills();
      saveScriptDraft();
    });
    $("#fVoiceRate").addEventListener("change", saveScriptDraft);
    $("#btnPreviewVoice").addEventListener("click", () => {
      const firstLine = ($("#fScript").value.trim().split(/[\n。！？!?]/)[0] || "").trim();
      previewVoiceText(firstLine || $("#fTopic").value.trim(), $("#btnPreviewVoice"), "▶ 试听");
    });

    $("#btnToggleInlineClone").addEventListener("click", () => {
      $("#inlineClonePanel").classList.toggle("hidden");
      syncInlineCloneKeyHint();
    });
    $("#btnCloseInlineClone").addEventListener("click", () => $("#inlineClonePanel").classList.add("hidden"));

    const cdz = $("#cloneDropzone"), cfi = $("#inlineCloneFile");
    cdz.addEventListener("click", () => cfi.click());
    cfi.addEventListener("change", () => {
      if (cfi.files[0]) setInlineCloneFile(cfi.files[0], "✓ 已载入本地录音文件，可先点「听原声」确认再克隆");
    });
    cdz.addEventListener("dragover", (e) => { e.preventDefault(); cdz.classList.add("drag"); });
    cdz.addEventListener("dragleave", () => cdz.classList.remove("drag"));
    cdz.addEventListener("drop", (e) => {
      e.preventDefault(); cdz.classList.remove("drag");
      const f = e.dataTransfer.files[0];
      if (f) setInlineCloneFile(f, "✓ 已载入本地录音文件，可先点「听原声」确认再克隆");
    });
    $("#btnInlineRecord").addEventListener("click", toggleInlineRecord);
    $("#btnPlayRecorded").addEventListener("click", () => {
      if (state.cloneAudioUrl) playPreviewAudio(state.cloneAudioUrl);
    });
    $("#inlineCloneProvider").addEventListener("change", syncInlineCloneKeyHint);
    $("#btnInlineCloneSubmit").addEventListener("click", submitInlineClone);

    $("#inlineClonedPills").addEventListener("click", async (e) => {
      const useBtn = e.target.closest("[data-use-clone]");
      if (useBtn) {
        $("#fVoice").value = useBtn.dataset.useClone;
        syncReviewVoice();
        renderClonedPills();
        saveScriptDraft();
        toast("已切换为该克隆音色", "ok");
        return;
      }
      const delBtn = e.target.closest("[data-del-clone]");
      if (delBtn) {
        if (!confirm("删除这个克隆音色？")) return;
        await api("DELETE", `/api/voices/cloned/${encodeURIComponent(delBtn.dataset.delClone)}`);
        await refreshVoices();
        toast("已删除克隆音色", "ok");
      }
    });

    // 一键场景模板（优先同步后端 /api/presets，保留本地兜底）
    $("#scenePresets").addEventListener("click", (e) => {
      const btn = e.target.closest("[data-preset]");
      if (!btn) return;
      const preset = applyScenePreset(btn.dataset.preset, { setDuration: true, persist: true });
      if (!preset) return;
      state.showAllTemplates = false;
      renderScriptTemplates();
      toast(`已套用「${preset.name}」场景配置（已同步节奏、运镜与文案模板）`, "ok", 2600);
    });

    // 一键复刻参考视频
    $("#btnUploadRefVideo")?.addEventListener("click", () => $("#refVideoInput")?.click());
    $("#refVideoInput")?.addEventListener("change", (e) => {
      if (e.target.files[0]) uploadRefVideo(e.target.files[0]);
      e.target.value = "";
    });
    $("#btnApplyReplicate")?.addEventListener("click", () => applyReplicate(false));
    $("#btnApplyReplicateDirect")?.addEventListener("click", () => applyReplicate(true));

    // 真人 3D 数字人（上传照片自动创建与切换）
    $("#btnUploadAvatar3d")?.addEventListener("click", () => $("#avatar3dInput")?.click());
    $("#avatar3dInput")?.addEventListener("change", (e) => {
      if (e.target.files[0]) uploadAvatar3d(e.target.files[0]);
      e.target.value = "";
    });
    $("#avatar3dGrid")?.addEventListener("click", async (e) => {
      const del = e.target.closest("[data-del-av3d]");
      if (del) {
        e.stopPropagation();
        if (!confirm("删除这个 3D 数字人？")) return;
        const aid = del.dataset.delAv3d;
        await api("DELETE", `/api/avatars/${encodeURIComponent(aid)}`);
        if (state.avatarId === aid) state.avatarId = "";
        await loadAvatars3d();
        toast("已删除 3D 数字人", "ok", 2000);
        return;
      }
      const card = e.target.closest("[data-av3d-id]");
      if (card) {
        const aid = card.dataset.av3dId;
        const togglingOff = state.avatarId === aid;
        state.avatarId = togglingOff ? "" : aid;
        if ($("#fAvatar")) $("#fAvatar").checked = !togglingOff;
        renderAvatars3d();
        if (state.project?.id) {
          const nextAv = { ...(state.project.avatar || {}), enabled: !togglingOff, avatar_id: state.avatarId };
          state.project.avatar = nextAv;
          api("PATCH", `/api/projects/${state.project.id}`, { avatar: nextAv }).catch(() => {});
        }
        toast(togglingOff ? "已取消选用该 3D 数字人" : "已启用该真人 3D 数字人出镜", "ok", 2200);
      }
    });

    // 文案模板点击套用 & 展开全部
    $("#scriptTemplateGrid")?.addEventListener("click", (e) => {
      const card = e.target.closest("[data-tpl-id]");
      if (card) applyScriptTemplate(card.dataset.tplId);
    });
    $("#btnToggleAllTpls")?.addEventListener("click", () => {
      state.showAllTemplates = !state.showAllTemplates;
      renderScriptTemplates();
    });

    // 一键按当前主题/场景生成口播文案
    $("#btnQuickGenScript")?.addEventListener("click", async () => {
      const pid = state.project?.id;
      if (!pid) return;
      const btn = $("#btnQuickGenScript");
      const orig = btn.textContent;
      btn.disabled = true; btn.textContent = "✨ 生成中…";
      try {
        const topic = $("#fTopic").value.trim() || state.project?.name || "实景视频介绍";
        const r = await api("POST", `/api/projects/${pid}/script/generate`, {
          topic,
          tone: $("#fTone")?.value.trim() || "专业、自然、有感染力",
          duration: Number($("#fDuration")?.value || 30),
          scene: state.scene,
          source: "auto",
        });
        $("#fScript").value = r.script || "";
        state.scriptSource = r.source || "local";
        state.activeTemplateId = "";
        renderScriptTemplates();
        toast(`已按${state.scene ? `「${state.presets[state.scene]?.name || state.scene}」` : "通用"}规则生成文案（约 ${r.estimate_duration}s）`, "ok", 2600);
      } catch (e) {
        toast("生成文案失败：" + e.message, "err", 4000);
      } finally {
        btn.disabled = false; btn.textContent = orig;
      }
    });

    // 文案导入与草稿自动保存
    $("#btnUploadScript").addEventListener("click", () => $("#scriptFileInput").click());
    $("#scriptFileInput").addEventListener("change", (e) => { loadScriptFile(e.target.files[0]); e.target.value = ""; });
    $("#fScript").addEventListener("input", () => {
      state.scriptSource = "user";
      if (state.activeTemplateId) {
        state.activeTemplateId = "";
        $$("#scriptTemplateGrid .tpl-card.active").forEach((c) => c.classList.remove("active"));
      }
      saveScriptDraft();
    });
    $("#fTopic").addEventListener("input", saveScriptDraft);

    // 步骤 1 → 步骤 2 双 CTA
    $("#btnGoReview").addEventListener("click", () => previewStoryboard(false));
    $("#btnAutoBuildDirect").addEventListener("click", () => previewStoryboard(true));

    // 步骤 2：逐镜调整与确认
    $("#btnAddShot").addEventListener("click", addNewShot);
    $("#btnReGenScript").addEventListener("click", () => previewStoryboard(false));
    $("#btnBack1").addEventListener("click", () => goStep(1));
    $("#btnGenerate").addEventListener("click", generate);
    $("#btnRegenerate").addEventListener("click", generate);
    $("#btnEditAgain").addEventListener("click", () => { goStep(2); });
    $("#btnCancelJob").addEventListener("click", async () => {
      if (!state.jobId) return;
      try { await api("POST", `/api/jobs/${state.jobId}/cancel`, {}); toast("正在取消…", "", 1500); }
      catch (e) { toast(e.message, "err"); }
    });

    $("#scriptLines").addEventListener("input", (e) => {
      const ta = e.target.closest(".sl-text");
      if (ta) {
        const idx = Number(ta.dataset.i);
        if (state.scriptLines[idx]) {
          state.scriptLines[idx].text = ta.value;
          const durEl = ta.closest(".script-line")?.querySelector(".sl-dur");
          if (durEl) durEl.textContent = `~${estLineSec(ta.value).toFixed(1)}s`;
          updateReviewSummary();
        }
        return;
      }
      const st = e.target.closest(".sl-start-input");
      if (st) {
        const idx = Number(st.dataset.i);
        const val = Math.max(0, Number(st.value) || 0);
        if (state.scriptLines[idx]) {
          state.scriptLines[idx].asset_start = val;
          // 防抖 350ms 实时刷新该视频入点秒数的真实画面缩略图
          const card = st.closest(".script-line");
          const aid = state.scriptLines[idx].asset_id;
          const pid = state.project?.id;
          clearTimeout(st._seekTimer);
          st._seekTimer = setTimeout(() => {
            const img = card?.querySelector(".sl-thumb img");
            if (img && pid && aid) {
              img.src = `/api/projects/${pid}/preview-frame?asset_id=${encodeURIComponent(aid)}&at=${val.toFixed(2)}&v=${Date.now()}`;
            }
          }, 350);
        }
        return;
      }
      const ti = e.target.closest(".sl-title-input");
      if (ti) {
        const idx = Number(ti.dataset.i);
        if (state.scriptLines[idx]) state.scriptLines[idx].title = ti.value;
      }
    });

    $("#scriptLines").addEventListener("change", (e) => {
      const effSel = e.target.closest(".sl-effect-sel");
      if (effSel) {
        const idx = Number(effSel.dataset.i);
        if (state.scriptLines[idx]) state.scriptLines[idx].effect = effSel.value;
        return;
      }
      const sel = e.target.closest(".sl-asset-sel");
      if (!sel) return;
      const idx = Number(sel.dataset.i);
      const aid = sel.value;
      const asset = visualAssets().find((a) => a.id === aid);
      if (state.scriptLines[idx] && asset) {
        state.scriptLines[idx].asset_id = aid;
        state.scriptLines[idx].asset_start = 0.0;
        state.scriptLines[idx].kind = asset.kind;
        state.scriptLines[idx].thumb_url = asset.thumb_url || null;
        renderScriptLines();
      }
    });

    $("#scriptLines").addEventListener("click", (e) => {
      const pv = e.target.closest("[data-preview-line]");
      if (pv) {
        const i = Number(pv.dataset.previewLine);
        const txt = state.scriptLines[i]?.text || "";
        if (!txt.trim()) return toast("该镜文案为空", "err");
        previewVoiceText(txt, pv, "🔊");
        return;
      }
      const up = e.target.closest("[data-move-up]");
      if (up) {
        const i = Number(up.dataset.moveUp);
        if (i > 0 && i < state.scriptLines.length) {
          [state.scriptLines[i - 1], state.scriptLines[i]] = [state.scriptLines[i], state.scriptLines[i - 1]];
          renderScriptLines();
        }
        return;
      }
      const dn = e.target.closest("[data-move-down]");
      if (dn) {
        const i = Number(dn.dataset.moveDown);
        if (i >= 0 && i + 1 < state.scriptLines.length) {
          [state.scriptLines[i], state.scriptLines[i + 1]] = [state.scriptLines[i + 1], state.scriptLines[i]];
          renderScriptLines();
        }
        return;
      }
      const del = e.target.closest("[data-del-line]");
      if (del) {
        const i = Number(del.dataset.delLine);
        if (state.scriptLines.length <= 1) return toast("至少保留一个分镜", "err");
        state.scriptLines.splice(i, 1);
        renderScriptLines();
      }
    });

    // BGM 试听与自定义上传
    $("#btnPreviewBgm").addEventListener("click", previewBgm);
    $("#btnUploadBgm").addEventListener("click", () => $("#bgmFileInput").click());
    $("#bgmFileInput").addEventListener("change", (e) => {
      if (e.target.files[0]) uploadCustomBgm(e.target.files[0]);
      e.target.value = "";
    });

    // 一键复制完整口播文案
    $("#btnCopyScript").addEventListener("click", async () => {
      const segs = state.project?.segments || [];
      const text = segs.length ? segs.map((s) => s.text).filter(Boolean).join("\n") : ($("#fScript")?.value || "").trim();
      if (!text) return toast("暂无可复制的口播文案", "err");
      try {
        await navigator.clipboard.writeText(text);
        toast("已复制完整口播文案到剪贴板", "ok", 2200);
      } catch (e) {
        const ta = document.createElement("textarea");
        ta.value = text; document.body.appendChild(ta); ta.select();
        document.execCommand("copy"); ta.remove();
        toast("已复制完整口播文案", "ok", 2200);
      }
    });

    // 快捷键：步骤 2 按 Ctrl/Cmd + Enter 立即生成
    document.addEventListener("keydown", (e) => {
      if ((e.ctrlKey || e.metaKey) && e.key === "Enter" && state.step === 2 && !$("#btnGenerate").disabled) {
        e.preventDefault();
        generate();
      }
    });

    // 顶部步骤条切换
    $$(".step-chip").forEach((c) => c.addEventListener("click", () => {
      const n = Number(c.dataset.step);
      if (n === 2 && !state.scriptLines.length) {
        if (!visualAssets().length) return toast("请先上传图片或视频素材", "err");
        previewStoryboard(false);
        return;
      }
      goStep(n);
    }));
  }

  const DEFAULT_TOPIC_BY_SCENE = {
    realestate: "这套实景好房",
    social: "这个宝藏好物",
    tech: "这款新品",
    vlog: "这座城市",
  };

  function renderScriptTemplates() {
    const grid = $("#scriptTemplateGrid");
    if (!grid) return;
    const all = state.templates || [];
    const activeScene = state.scene;
    let list = all;
    if (activeScene && !state.showAllTemplates) {
      list = all.filter((t) => t.scene === activeScene);
    } else if (!activeScene && !state.showAllTemplates) {
      // 未选场景时，默认展示 4 个场景各 1 套代表模板，避免铺满屏幕
      const seen = new Set();
      list = all.filter((t) => {
        if (seen.has(t.scene)) return false;
        seen.add(t.scene);
        return true;
      });
    }
    const labelEl = $("#tplSceneLabel");
    if (labelEl) {
      if (activeScene && !state.showAllTemplates) {
        const p = state.presets[activeScene];
        labelEl.textContent = `（${p ? p.name : activeScene} · ${list.length} 套）`;
      } else {
        labelEl.textContent = `（全部场景 · 共 ${all.length} 套）`;
      }
    }
    const toggleBtn = $("#btnToggleAllTpls");
    if (toggleBtn) {
      toggleBtn.textContent = state.showAllTemplates
        ? (activeScene ? "只看当前场景" : "收起为精选 4 套")
        : `展开全部 ${all.length} 套`;
    }
    grid.innerHTML = list.map((t) => {
      const p = state.presets[t.scene];
      const icon = p?.icon || "📝";
      const isAct = state.activeTemplateId === t.id;
      return `<button type="button" class="tpl-card${isAct ? " active" : ""}" data-tpl-id="${esc(t.id)}" title="${esc(t.desc)}">
        <div class="tpl-card-top">
          <span>${icon} ${esc(t.name)}</span>
          <span class="tpl-tag">${esc(t.tag)}</span>
        </div>
        <div class="tpl-desc">${esc(t.desc)}</div>
      </button>`;
    }).join("");
  }

  const FALLBACK_PRESETS = {
    realestate: { id: "realestate", name: "房产实景带看", theme_id: "estate_warm", tone: "沉稳真诚、第一视角实景带看口吻，按入户动线推进，突出采光格局与真实居住体验", duration: 45, transition: "natural", voice_rate: "+0%", intro: false, summary_hint: "68 样本蒸馏 · 第一视角入户动线 · 单镜 2.8–4.5s · 硬切/微叠化 ≤0.3s · BGM 轻底噪" },
    social: { id: "social", name: "抖音/小红书竖屏种草", theme_id: "vertical_vlog", tone: "轻快高能、第一人称真实种草，直击痛点、结果前置、短句高频切镜", duration: 28, transition: "none", voice_rate: "+10%", intro: false, summary_hint: "78 样本蒸馏 · 21–34s 完播峰值 · 单镜 1.5–2.5s · 1.3s 痛点钩子 · 利落直切" },
    tech: { id: "tech", name: "产品 / 科技数码评测", theme_id: "tech_dark", tone: "冷静克制、专业实测、高信息密度，结论前置并在中段客观指出优缺点", duration: 45, transition: "natural", voice_rate: "+5%", intro: false, summary_hint: "76 样本蒸馏 · 结论前置 + 中段客观优缺点 · 单镜 2.0–3.2s · 微距 B-Roll 切镜" },
    vlog: { id: "vlog", name: "生活 / 旅行 Vlog", theme_id: "warm_story", tone: "温暖治愈、第一视角沉浸叙事，有画面呼吸感与情绪余韵，像和朋友轻声聊天", duration: 45, transition: "natural", voice_rate: "-5%", intro: false, summary_hint: "80 样本蒸馏 · 五景别叙事 + 呼吸感节奏 · 单镜 2.2–3.8s · 温暖氛围 BGM" },
  };

  function setSelectIfValid(el, val, fallback = "") {
    if (!el) return;
    if (val != null && [...el.options].some((o) => o.value === String(val))) {
      el.value = String(val);
    } else if (fallback && [...el.options].some((o) => o.value === fallback)) {
      el.value = fallback;
    }
  }

  function applyScenePreset(sceneId, { setDuration = true, persist = true } = {}) {
    const preset = state.presets[sceneId] || FALLBACK_PRESETS[sceneId];
    if (!preset) return null;
    state.scene = sceneId;
    $$("#scenePresets .preset-chip").forEach((b) => b.classList.toggle("active", b.dataset.preset === sceneId));
    selectTheme(preset.theme_id || preset.theme, persist);
    if ($("#fTone")) $("#fTone").value = preset.tone || "";
    if (setDuration && $("#fDuration")) $("#fDuration").value = String(preset.duration || 30);
    setSelectIfValid($("#fTransition"), preset.transition || "natural", "natural");
    setSelectIfValid($("#fVoiceRate"), preset.voice_rate || "+0%", "+0%");
    if ($("#fIntroOutro")) $("#fIntroOutro").checked = Boolean(preset.intro);
    renderSceneHint();
    if (persist && state.project?.id) {
      const nextSettings = { ...(state.project.settings || {}), scene: sceneId };
      state.project.settings = nextSettings;
      api("PATCH", `/api/projects/${state.project.id}`, {
        settings: nextSettings,
        voice_rate: $("#fVoiceRate")?.value || "+0%",
      }).catch(() => {});
    }
    return preset;
  }

  function applyScriptTemplate(tplId) {
    const tpl = (state.templates || []).find((t) => t.id === tplId);
    if (!tpl) return;
    // 若当前未选该模板对应场景，同步并持久化场景预设
    if (tpl.scene && state.scene !== tpl.scene) {
      applyScenePreset(tpl.scene, { setDuration: false, persist: true });
    }
    const topicVal = $("#fTopic")?.value.trim() || DEFAULT_TOPIC_BY_SCENE[tpl.scene] || "本期主题";
    const filled = String(tpl.body || "").replaceAll("{topic}", topicVal);
    $("#fScript").value = filled;
    if ($("#fDuration") && tpl.duration) $("#fDuration").value = String(tpl.duration);
    state.scriptSource = "user";
    state.activeTemplateId = tpl.id;
    renderScriptTemplates();
    saveScriptDraft();
    toast(`已套用「${tpl.name}」文案模板，可直接微调或点下一步`, "ok", 2600);
  }

  function renderSceneHint() {
    const el = $("#sceneHint");
    if (!el) return;
    const p = state.scene ? (state.presets[state.scene] || FALLBACK_PRESETS[state.scene]) : null;
    if (!p || !p.summary_hint) {
      el.classList.add("hidden");
      el.innerHTML = "";
      return;
    }
    el.innerHTML = `💡 <b>${esc(p.name)}</b>：${esc(p.summary_hint)}`;
    el.classList.remove("hidden");
  }

  async function loadPresets() {
    try {
      const r = await api("GET", "/api/presets");
      const list = r.presets || [];
      state.presets = Object.fromEntries(list.map((p) => [p.id, p]));
      state.templates = list.flatMap((p) => p.templates || []);
      renderScriptTemplates();
    } catch (e) {
      state.presets = {};
      state.templates = [];
    }
  }

  // ---------------- 一键复刻参考视频 ----------------
  function renderRefBlueprint() {
    const body = $("#refBlueprintBody");
    if (!body) return;
    const bp = state.refBlueprint;
    if (!bp || !(bp.shots || []).length) {
      body.classList.add("hidden");
      return;
    }
    body.classList.remove("hidden");
    const sumEl = $("#refSummary");
    if (sumEl) {
      sumEl.innerHTML = `✅ 已拆解 <b>${esc(bp.filename || "参考视频")}</b>：${esc(bp.summary || "")}`;
    }
    const strip = $("#refShotsStrip");
    if (strip) {
      strip.innerHTML = (bp.shots || []).map((s) => `
        <div class="rep-shot" title="${esc(s.role)} · ${s.start}s–${s.end}s">
          ${s.thumb_url ? `<img src="${esc(s.thumb_url)}?v=${Date.now()}" alt="">` : `<div style="height:68px;background:#161b26"></div>`}
          <div class="rep-shot-meta"><span>#${s.index} ${esc(s.role)}</span><b>${Number(s.duration || 0).toFixed(1)}s</b></div>
        </div>
      `).join("");
    }
  }

  async function uploadRefVideo(file) {
    const pid = state.project?.id;
    if (!pid) return;
    const btn = $("#btnUploadRefVideo");
    const orig = btn.textContent;
    btn.disabled = true; btn.textContent = "⏳ 正在拆解参考视频…";
    try {
      const fd = new FormData();
      fd.append("file", file);
      const r = await api("POST", `/api/projects/${pid}/replicate/analyze`, fd, true);
      state.refBlueprint = r.blueprint || null;
      if (state.project) {
        state.project.settings = { ...(state.project.settings || {}), reference: state.refBlueprint };
      }
      renderRefBlueprint();
      const rec = state.refBlueprint?.recommended;
      if (rec?.scene) {
        applyScenePreset(rec.scene, { setDuration: false, persist: false });
        if (rec.theme_id) selectTheme(rec.theme_id, false);
        setSelectIfValid($("#fTransition"), rec.transition, "natural");
        setSelectIfValid($("#fVoiceRate"), rec.voice_rate, "+0%");
      }
      toast(`参考视频拆解完成（${state.refBlueprint?.shot_count || 0} 镜），点「一键复刻」即可套用到你的素材`, "ok", 3500);
    } catch (e) {
      toast("参考视频分析失败：" + e.message, "err", 5000);
    } finally {
      btn.disabled = false; btn.textContent = orig;
    }
  }

  async function applyReplicate(autoRender = false) {
    const pid = state.project?.id;
    if (!pid) return;
    if (!state.refBlueprint) return toast("请先上传参考视频", "err");
    if (!visualAssets().length) return toast("请先上传至少 1 张你自己的图片或视频素材", "err");
    const btn = autoRender ? $("#btnApplyReplicateDirect") : $("#btnApplyReplicate");
    const orig = btn.textContent;
    btn.disabled = true; btn.textContent = autoRender ? "⚡ 正在复刻并出片…" : "✨ 正在复刻分镜…";
    try {
      const timingMode = $("#refTimingMode")?.value || "strict_rhythm";
      const r = await api("POST", `/api/projects/${pid}/replicate/apply`, {
        topic: $("#fTopic")?.value.trim() || "",
        script: $("#fScript")?.value.trim() || "",
        timing_mode: timingMode,
      });
      if (r.script) $("#fScript").value = r.script;
      state.scriptSource = r.script_source || "local_replica";
      state.scriptLines = r.lines || [];
      if (state.project) {
        state.project.settings = { ...(state.project.settings || {}), timing_mode: r.timing_mode || timingMode };
      }
      const rec = r.recommended || {};
      if (rec.scene) applyScenePreset(rec.scene, { setDuration: false, persist: false });
      if (rec.theme_id) selectTheme(rec.theme_id, false);
      if (rec.transition) setSelectIfValid($("#fTransition"), rec.transition, "natural");
      if (rec.voice_rate) setSelectIfValid($("#fVoiceRate"), rec.voice_rate, "+0%");
      renderScriptLines();
      goStep(2);
      toast(`已按参考视频复刻 ${state.scriptLines.length} 个镜头（${timingMode === "strict_rhythm" ? "严格卡点" : "口播优先"}）！`, "ok", 2800);
      if (autoRender) generate();
    } catch (e) {
      toast("一键复刻失败：" + e.message, "err", 5000);
    } finally {
      btn.disabled = false; btn.textContent = orig;
    }
  }

  // ---------------- 真人 3D 数字人 ----------------
  function renderAvatars3d() {
    const grid = $("#avatar3dGrid");
    if (!grid) return;
    const list = state.avatars || [];
    if (!list.length) {
      grid.innerHTML = `<span class="muted" style="font-size:12px">还没有自定义 3D 数字人，点击右侧上传一张正面人像照即可自动生成</span>`;
      return;
    }
    grid.innerHTML = list.map((a) => {
      const isAct = state.avatarId === a.id;
      return `<div class="av3d-card${isAct ? " active" : ""}" data-av3d-id="${esc(a.id)}" title="点击启用/取消该真人 3D 数字人">
        ${isAct ? `<span class="av3d-badge">使用中 ✓</span>` : `<span class="av3d-badge" style="background:rgba(15,20,30,.75);color:#cbd5e1">3D 真人</span>`}
        <img src="${esc(a.preview_url || a.thumb_url)}" alt="${esc(a.name)}">
        <div class="av3d-foot">
          <span>${esc(a.name)}</span>
          <button type="button" class="av3d-del" data-del-av3d="${esc(a.id)}" title="删除">✕</button>
        </div>
      </div>`;
    }).join("");
  }

  async function loadAvatars3d() {
    try {
      const r = await api("GET", "/api/avatars");
      state.avatars = r.avatars || [];
      renderAvatars3d();
    } catch (e) {
      state.avatars = [];
    }
  }

  async function uploadAvatar3d(file) {
    const btn = $("#btnUploadAvatar3d");
    const orig = btn.textContent;
    btn.disabled = true; btn.textContent = "✨ 正在构建 3D 数字人…";
    try {
      const fd = new FormData();
      fd.append("file", file);
      const customName = ($("#avatar3dName")?.value || "").trim() || file.name.replace(/\.[^.]+$/, "").slice(0, 16) || "我的 3D 数字人";
      fd.append("name", customName);
      const r = await api("POST", "/api/avatars/create", fd, true);
      const av = r.avatar;
      if (av?.id) {
        state.avatarId = av.id;
        if ($("#fAvatar")) $("#fAvatar").checked = true;
        if (state.project?.id) {
          const nextAv = { ...(state.project.avatar || {}), enabled: true, avatar_id: av.id };
          state.project.avatar = nextAv;
          api("PATCH", `/api/projects/${state.project.id}`, { avatar: nextAv }).catch(() => {});
        }
      }
      await loadAvatars3d();
      toast(`真人 3D 数字人「${av?.name || customName}」已创建并自动启用！`, "ok", 3200);
    } catch (e) {
      toast("创建 3D 数字人失败：" + e.message, "err", 5000);
    } finally {
      btn.disabled = false; btn.textContent = orig;
    }
  }

  // ---------------- V3：可视化审片台 / 色调参考 / 自然语言搜素材 / 听感诊断 / Suno配乐词 ----------------
  function fmtReviewTime(sec) {
    const s = Math.max(0, Number(sec) || 0);
    const mm = String(Math.floor(s / 60)).padStart(2, "0");
    const ss = (s % 60).toFixed(1).padStart(4, "0");
    return `${mm}:${ss}`;
  }

  function renderReviewNotes() {
    const box = $("#reviewNotesList");
    if (!box) return;
    const notes = state.reviewNotes || [];
    if (!notes.length) {
      box.innerHTML = `<div class="muted" style="font-size:12px">还没有审片打点。播放时随时暂停并记录修改意见，完成后可一键复制修改清单或直达对应分镜微调。</div>`;
      return;
    }
    const catMap = { visual: "画面", text: "文案", pacing: "节奏", motion: "动效", audio: "配音" };
    box.innerHTML = notes.map((n) => {
      const boxTag = n.bbox ? ` · 框选(${Math.round(n.bbox.x * 100)}%,${Math.round(n.bbox.y * 100)}%)` : "";
      const segBtn = n.segment_index ? `<button type="button" class="btn ghost" style="padding:2px 7px;font-size:11.5px" data-rn-jump="${Number(n.segment_index) - 1}">改第${n.segment_index}镜</button>` : "";
      return `<div class="review-note-item">
        <span class="rn-time" data-rn-seek="${Number(n.time_sec || 0)}" title="点击跳转到该帧">${fmtReviewTime(n.time_sec)}</span>
        <span class="rn-meta">${esc(catMap[n.category] || "画面")}${n.segment_index ? ` · 镜${n.segment_index}` : ""}${boxTag}</span>
        <span class="rn-text">${esc(n.comment)}</span>
        ${segBtn}
        <button type="button" class="icon-btn" data-rn-del="${esc(n.id)}" title="删除">✕</button>
      </div>`;
    }).join("");
  }

  function drawReviewBox(box) {
    const cv = $("#reviewCanvas");
    if (!cv) return;
    const rect = cv.getBoundingClientRect();
    if (rect.width > 0 && rect.height > 0) {
      cv.width = Math.round(rect.width);
      cv.height = Math.round(rect.height);
    }
    const ctx = cv.getContext("2d");
    ctx.clearRect(0, 0, cv.width, cv.height);
    if (!box) return;
    const x = box.x * cv.width, y = box.y * cv.height, w = box.w * cv.width, h = box.h * cv.height;
    ctx.strokeStyle = "#f5d89e";
    ctx.lineWidth = 2.5;
    ctx.fillStyle = "rgba(216,162,74,0.16)";
    ctx.fillRect(x, y, w, h);
    ctx.strokeRect(x, y, w, h);
  }

  function bindV3Workflow() {
    // 1) 素材自然语言搜索
    let searchTimer = null;
    $("#assetSearchInput")?.addEventListener("input", (e) => {
      const q = (e.target.value || "").trim();
      clearTimeout(searchTimer);
      if (!q) { state.assetSearchIds = null; renderAssets(); return; }
      searchTimer = setTimeout(async () => {
        const pid = state.project?.id;
        if (!pid) return;
        try {
          const r = await api("GET", `/api/projects/${pid}/assets/search?q=${encodeURIComponent(q)}`);
          state.assetSearchIds = new Set((r.results || []).map((x) => x.asset_id));
          renderAssets();
        } catch (err) {}
      }, 240);
    });
    $("#btnClearAssetSearch")?.addEventListener("click", () => {
      if ($("#assetSearchInput")) $("#assetSearchInput").value = "";
      state.assetSearchIds = null;
      renderAssets();
    });

    // 2) 素材卡片：一键设为全片参考色调（自动 3D LUT）
    $("#assetGrid")?.addEventListener("click", async (e) => {
      const lutBtn = e.target.closest("[data-color-ref]");
      if (!lutBtn) return;
      e.stopPropagation();
      const pid = state.project?.id;
      if (!pid) return;
      const aid = lutBtn.dataset.colorRef;
      const cur = (state.project?.settings || {}).color_ref_asset_id || "";
      const nextId = cur === aid ? "" : aid;
      try {
        const r = await api("POST", `/api/projects/${pid}/color-match`, { ref_asset_id: nextId, strength: 0.78 });
        state.project.settings = { ...(state.project.settings || {}), color_ref_asset_id: r.ref_asset_id || "" };
        renderAssets();
        toast(nextId ? `已设为全片参考色调：渲染时自动生成 3D LUT 统一色温` : "已取消参考色调统一", "ok", 2800);
      } catch (err) { toast(err.message, "err"); }
    });

    // 3) 分镜切换为代码动效 mg:* 时立即刷新缩略图与运镜
    $("#scriptLines")?.addEventListener("change", (e) => {
      const sel = e.target.closest(".sl-asset-sel");
      if (!sel || !String(sel.value).startsWith("mg:")) return;
      const idx = Number(sel.dataset.i);
      if (state.scriptLines[idx]) {
        state.scriptLines[idx].asset_id = sel.value;
        state.scriptLines[idx].asset_start = 0.0;
        state.scriptLines[idx].kind = "mg";
        state.scriptLines[idx].effect = "none";
        state.scriptLines[idx].thumb_url = null;
        renderScriptLines();
      }
    });

    // 4) 听感诊断 & 一键推荐修音预设
    $("#btnDiagnoseAudio")?.addEventListener("click", async () => {
      const pid = state.project?.id;
      if (!pid) return;
      const btn = $("#btnDiagnoseAudio");
      btn.disabled = true; btn.textContent = "🩺 诊断中…";
      try {
        const r = await api("POST", `/api/projects/${pid}/audio/diagnose`, {});
        if (r.recommended_preset) setSelectIfValid($("#fVoiceEnhance"), r.recommended_preset, "studio");
        toast(r.summary || "诊断完成", "ok", 4200);
      } catch (err) { toast(err.message, "err"); }
      finally { btn.disabled = false; btn.textContent = "🩺 听感诊断"; }
    });

    // 5) 生成并复制 Suno AI 配乐提示词
    $("#btnSunoPrompt")?.addEventListener("click", async () => {
      const pid = state.project?.id;
      if (!pid) return;
      const btn = $("#btnSunoPrompt");
      btn.disabled = true; btn.textContent = "🎼 生成中…";
      try {
        const r = await api("POST", `/api/projects/${pid}/bgm/suno-prompt`, {
          scene: state.scene,
          script: ($("#fScript")?.value || "").trim(),
        });
        const txt = r.suno_prompt || "";
        try { await navigator.clipboard.writeText(txt); } catch (e) {}
        toast(`已复制 Suno 提示词：${txt.slice(0, 56)}…`, "ok", 5000);
      } catch (err) { toast(err.message, "err"); }
      finally { btn.disabled = false; btn.textContent = "🎼 Suno配乐词"; }
    });

    // 6) 可视化审片台：播放时间同步、Canvas 框选、添加/跳转/复制清单
    const vid = $("#resultVideo");
    const cv = $("#reviewCanvas");
    if (vid) {
      const syncT = () => { if ($("#reviewCurTime")) $("#reviewCurTime").textContent = fmtReviewTime(vid.currentTime); };
      vid.addEventListener("timeupdate", syncT);
      vid.addEventListener("pause", syncT);
    }
    $("#btnToggleReviewBox")?.addEventListener("click", () => {
      if (!cv) return;
      const turningOn = cv.classList.contains("hidden");
      cv.classList.toggle("hidden", !turningOn);
      $("#btnToggleReviewBox").textContent = turningOn ? "✓ 退出画面框选" : "📐 开启画面框选";
      if (turningOn && vid && !vid.paused) vid.pause();
      if (turningOn) {
        drawReviewBox(state.reviewBox);
        toast("请在视频画面上拖动框选要修改的区域", "", 2200);
      } else {
        state.reviewBox = null;
        $("#reviewBoxHint")?.classList.add("hidden");
      }
    });
    if (cv) {
      let dragging = false, sx = 0, sy = 0;
      const normPt = (ev) => {
        const r = cv.getBoundingClientRect();
        return [
          Math.max(0, Math.min(1, (ev.clientX - r.left) / Math.max(1, r.width))),
          Math.max(0, Math.min(1, (ev.clientY - r.top) / Math.max(1, r.height))),
        ];
      };
      cv.addEventListener("pointerdown", (ev) => {
        if (vid && !vid.paused) vid.pause();
        dragging = true;
        [sx, sy] = normPt(ev);
        state.reviewBox = { x: sx, y: sy, w: 0.01, h: 0.01 };
        drawReviewBox(state.reviewBox);
      });
      cv.addEventListener("pointermove", (ev) => {
        if (!dragging) return;
        const [cx, cy] = normPt(ev);
        state.reviewBox = {
          x: Math.min(sx, cx), y: Math.min(sy, cy),
          w: Math.max(0.02, Math.abs(cx - sx)), h: Math.max(0.02, Math.abs(cy - sy)),
        };
        drawReviewBox(state.reviewBox);
      });
      const endDrag = () => {
        if (!dragging) return;
        dragging = false;
        const hint = $("#reviewBoxHint");
        if (hint && state.reviewBox) {
          hint.textContent = `已框选区域：x=${Math.round(state.reviewBox.x * 100)}%, y=${Math.round(state.reviewBox.y * 100)}%, w=${Math.round(state.reviewBox.w * 100)}%, h=${Math.round(state.reviewBox.h * 100)}%`;
          hint.classList.remove("hidden");
        }
        $("#reviewComment")?.focus();
      };
      cv.addEventListener("pointerup", endDrag);
      cv.addEventListener("pointerleave", endDrag);
    }

    $("#btnAddReviewNote")?.addEventListener("click", async () => {
      const pid = state.project?.id;
      if (!pid) return;
      const comment = ($("#reviewComment")?.value || "").trim();
      if (!comment) return toast("请填写修改意见", "err");
      try {
        const r = await api("POST", `/api/projects/${pid}/review-notes`, {
          time_sec: vid ? Number(vid.currentTime || 0) : 0,
          category: $("#reviewCategory")?.value || "visual",
          bbox: state.reviewBox,
          comment,
        });
        state.reviewNotes = r.notes || [];
        if ($("#reviewComment")) $("#reviewComment").value = "";
        state.reviewBox = null;
        drawReviewBox(null);
        $("#reviewBoxHint")?.classList.add("hidden");
        renderReviewNotes();
        toast("已记录审片修改点", "ok", 2000);
      } catch (err) { toast(err.message, "err"); }
    });

    $("#btnCopyReviewList")?.addEventListener("click", async () => {
      const pid = state.project?.id;
      if (!pid) return;
      try {
        const r = await api("POST", `/api/projects/${pid}/review-notes/checklist`, {});
        if (!r.count) return toast("暂无审片修改记录", "");
        try { await navigator.clipboard.writeText(r.markdown); } catch (e) {}
        toast(`已复制 ${r.count} 条审片修改清单到剪贴板`, "ok", 3000);
      } catch (err) { toast(err.message, "err"); }
    });

    $("#reviewNotesList")?.addEventListener("click", async (e) => {
      const seek = e.target.closest("[data-rn-seek]");
      if (seek && vid) {
        vid.currentTime = Number(seek.dataset.rnSeek || 0);
        vid.pause();
        return;
      }
      const jump = e.target.closest("[data-rn-jump]");
      if (jump) {
        const idx = Number(jump.dataset.rnJump || 0);
        goStep(2);
        const ta = $$("#scriptLines .sl-text")[idx];
        if (ta) { ta.scrollIntoView({ behavior: "smooth", block: "center" }); ta.focus(); }
        return;
      }
      const del = e.target.closest("[data-rn-del]");
      if (del && state.project?.id) {
        try {
          const r = await api("DELETE", `/api/projects/${state.project.id}/review-notes/${encodeURIComponent(del.dataset.rnDel)}`);
          state.reviewNotes = r.notes || [];
          renderReviewNotes();
        } catch (err) { toast(err.message, "err"); }
      }
    });
  }

  async function init() {
    bind();
    bindV3Workflow();
    try {
      await Promise.all([loadThemes(), loadPresets(), loadAvatars3d(), loadBgmTracks(), refreshVoices(), loadSettingsQuietly()]);
      await loadProjects();
      goStep(1);
    } catch (e) { toast("初始化失败：" + e.message, "err", 6000); }
  }
  init();
})();
