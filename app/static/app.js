/* AI 视频生成器 —— 传图片/视频 → 传文字或 AI 生成 → 克隆语音直接出片（原生 JS，无依赖） */
(() => {
  "use strict";
  const $ = (s, r = document) => r.querySelector(s);
  const $$ = (s, r = document) => [...r.querySelectorAll(s)];
  const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

  const state = {
    project: null, voices: [], cloneProviders: [], jobTimer: null,
    orientation: "horizontal", scriptMode: "text", scriptSource: "user",
    settings: null, providers: [], stockItems: [],
    step: 1, scriptLines: [], dragId: null, jobId: null,
  };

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

  // ---------------- 步骤切换 ----------------
  function goStep(n) {
    state.step = Math.max(1, Math.min(4, n));
    $$(".wizard-step").forEach((s) => s.classList.toggle("hidden", s.id !== `wz-${state.step}`));
    $$(".step-chip").forEach((c) => {
      const s = Number(c.dataset.step);
      c.classList.toggle("active", s === state.step);
      c.classList.toggle("done", s < state.step);
    });
    window.scrollTo({ top: 0, behavior: "smooth" });
  }

  function setScriptMode(mode) {
    state.scriptMode = mode === "ai" ? "ai" : "text";
    $$("#scriptModeToggle button").forEach((b) => b.classList.toggle("active", b.dataset.mode === state.scriptMode));
    $("#modeTextBox").classList.toggle("hidden", state.scriptMode !== "text");
    $("#modeAiBox").classList.toggle("hidden", state.scriptMode !== "ai");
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
    clearInterval(state.jobTimer);
    state.jobTimer = null;
    state.jobId = null;
    $("#btnCancelJob").classList.add("hidden");
    $("#progressBox").classList.add("hidden");
    const genBtn = $("#btnGenerate");
    if (genBtn) { genBtn.disabled = false; genBtn.textContent = "🎬 立即生成视频"; }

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

    const isVertical = rt.aspect === "9:16" || rt.width < rt.height;
    state.orientation = isVertical ? "vertical" : "horizontal";
    $$("#orientationToggle button").forEach((b) => b.classList.toggle("active", b.dataset.value === state.orientation));

    // 若项目未指定自定义音色且存在克隆音色，优先选中第一个克隆音色
    const cloned = state.voices.filter((v) => v.cloned);
    const savedVoice = p.voice || "";
    const defaultVoice = (!savedVoice || savedVoice === "zh-CN-XiaoxiaoNeural") && cloned.length
      ? cloned[0].id
      : (savedVoice || "zh-CN-XiaoxiaoNeural");
    if (state.voices.some((v) => v.id === defaultVoice)) {
      $("#fVoice").value = defaultVoice;
    }
    const rateSel = $("#fVoiceRate");
    if (rateSel) rateSel.value = p.voice_rate || "+0%";
    $("#fAvatar").checked = (p.avatar || {}).enabled === true;
    $("#fIntroOutro").checked = rt.intro !== false;

    const byId = Object.fromEntries((p.assets || []).map((a) => [a.id, a]));
    state.scriptLines = (p.segments || [])
      .filter((s) => s.asset_id && s.text && byId[s.asset_id])
      .map((s) => {
        const a = byId[s.asset_id];
        return {
          asset_id: s.asset_id, asset_start: Number(s.asset_start || 0),
          text: s.text, title: s.title || "",
          effect: s.effect || "kenburns", transition: s.transition || "fade",
          reason: s.match_reason || "",
          asset_name: a.name || "", kind: a.kind || "image",
          thumb_url: a.thumb_url || null,
        };
      });
    renderScriptLines();
    renderAssets();
    renderResult();
  }

  // ---------------- 素材（排序） ----------------
  function visualAssets() {
    return (state.project?.assets || []).filter((a) => a.kind === "image" || a.kind === "video");
  }

  function renderAssets() {
    const grid = $("#assetGrid");
    const assets = visualAssets();
    $("#assetCount").textContent = `${assets.length} 个素材`;
    $("#assetEmpty").classList.toggle("hidden", assets.length > 0);
    grid.innerHTML = assets.map((a, i) => {
      const meta = a.kind === "video" ? `视频 · ${Number(a.duration || 0).toFixed(1)}s` : "图片";
      const cap = a.caption ? `<div class="asset-ai-desc" title="${esc(a.caption)}">👁 ${esc(a.caption)}</div>` : "";
      return `<div class="asset-card" draggable="true" data-id="${esc(a.id)}">
        <div class="asset-drag" title="拖动调整顺序">⋮⋮</div>
        ${a.thumb_url ? `<img src="${esc(a.thumb_url)}?t=${a.created_at}" loading="lazy" alt="" draggable="false">` : ""}
        <div class="asset-order">${i + 1}</div>
        <button class="asset-del" data-del="${esc(a.id)}" title="删除">✕</button>
        <div class="asset-foot">
          <div class="asset-caption" title="${esc(a.name)}">${esc(a.name)} · <span class="muted">${meta}</span></div>
          ${cap}
        </div>
      </div>`;
    }).join("");
  }

  function persistOrder() {
    const pid = state.project?.id;
    const ids = $$("#assetGrid .asset-card").map((c) => c.dataset.id);
    if (!pid || !ids.length) return;
    // 同步更新本地内存中的素材顺序
    const byId = Object.fromEntries((state.project.assets || []).map((a) => [a.id, a]));
    const ordered = ids.map((id) => byId[id]).filter(Boolean);
    const rest = (state.project.assets || []).filter((a) => !ids.includes(a.id));
    state.project.assets = ordered.concat(rest);
    api("POST", `/api/projects/${pid}/assets/reorder`, { ids })
      .catch((e) => toast("保存排序失败：" + e.message, "err"));
  }

  // ---------------- 结果 ----------------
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
    const segs = p.segments || [];
    const srcTag = (p.ai_script_source || "").startsWith("llm") ? " · AI 文案" : "";
    $("#resultMeta").textContent = `时长 ${p.output_duration || 0} 秒 · ${segs.length} 个镜头 · ${vertical ? "竖屏 9:16" : "横屏 16:9"}${srcTag}${p.version ? ` · 第 ${p.version} 版` : ""}`;
    const vl = $("#variantList");
    const variants = (p.settings || {}).variants || [];
    if (variants.length) {
      vl.classList.remove("hidden");
      vl.innerHTML = variants.map((x) => `<div class="variant-item">
        <span>版本 ${Number(x.index) + 1}${x.error ? "（失败）" : ""}</span>
        ${x.error ? `<span class="muted">${esc(x.error)}</span>` : `<a class="btn ghost" href="/api/projects/${p.id}/variants/${esc((x.output || "").split("/").pop())}" download>⬇ 下载</a>`}
      </div>`).join("");
    } else { vl.classList.add("hidden"); vl.innerHTML = ""; }
  }

  // ---------------- 上传素材 ----------------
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

  // ---------------- 在线素材 ----------------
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

  // ---------------- 步骤 2：上传文字 / AI 生成 / 试听音色 ----------------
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
        setScriptMode("text");
        toast(`已读取文档：${file.name}`, "ok");
        saveScriptDraft();
      } catch (e) { toast(e.message, "err", 4000); }
      return;
    }
    const reader = new FileReader();
    reader.onload = () => {
      $("#fScript").value = String(reader.result || "").trim();
      state.scriptSource = "user";
      setScriptMode("text");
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
      }).catch(() => {});
    }, 700);
  }

  async function aiGenerateScriptOnly() {
    const pid = state.project?.id;
    if (!pid) return;
    const topic = $("#fTopic").value.trim();
    if (!topic) { $("#fTopic").focus(); return toast("请填写视频主题或核心介绍", "err"); }
    const btn = $("#btnAiGenOnly");
    btn.disabled = true; btn.textContent = "正在生成文案…";
    try {
      const r = await api("POST", `/api/projects/${pid}/script/generate`, {
        topic,
        tone: $("#fTone").value.trim() || "专业、自然、有感染力",
        duration: Number($("#fDuration").value || 30),
        extra: $("#fExtra").value.trim(),
        source: "auto",
      });
      if (state.project?.id !== pid) return;
      $("#fScript").value = r.script || "";
      state.scriptSource = r.source || "local";
      setScriptMode("text");
      toast(r.source === "llm" ? "✨ AI 文案已生成，可直接修改" : "已按本地模板生成文案（配置大模型后可由 AI 撰写）", "ok", 3500);
    } catch (e) { toast(e.message, "err", 5000); }
    finally { btn.disabled = false; btn.textContent = "✨ 先生成文案预览"; }
  }

  async function previewSelectedVoice() {
    const pid = state.project?.id;
    if (!pid) return;
    const voice = $("#fVoice").value;
    const rate = $("#fVoiceRate")?.value || "+0%";
    const firstLine = ($("#fScript").value.trim().split(/[\n。！？!?]/)[0] || "").trim();
    const sample = firstLine.slice(0, 40) || "你好，欢迎观看本期视频介绍。";
    const btn = $("#btnPreviewVoice");
    btn.disabled = true; btn.textContent = "合成中…";
    try {
      const r = await api("POST", `/api/projects/${pid}/preview/voice`, { text: sample, voice, rate });
      new Audio(r.audio_url).play();
      toast(`正在播放试听（${Number(r.duration || 0).toFixed(1)}s）`, "ok", 2200);
    } catch (e) { toast("试听失败：" + e.message, "err", 5000); }
    finally { btn.disabled = false; btn.textContent = "▶ 试听"; }
  }

  // ---------------- 步骤 2 → 3：生成分镜预览 ----------------
  async function previewStoryboard() {
    const pid = state.project?.id;
    if (!pid) return;
    if (!visualAssets().length) { goStep(1); return toast("请先上传图片或视频素材", "err"); }

    const mode = state.scriptMode;
    const script = $("#fScript").value.trim();
    const topic = $("#fTopic").value.trim();
    if (mode === "text" && !script) {
      $("#fScript").focus();
      return toast("请输入或上传文字介绍，或切换到「AI 自动生成」", "err");
    }
    if (mode === "ai" && !topic && !script) {
      $("#fTopic").focus();
      return toast("请填写视频主题或核心介绍", "err");
    }

    const btn = $("#btnNext2"); btn.disabled = true; btn.textContent = "正在生成分镜…";
    try {
      const r = await api("POST", `/api/projects/${pid}/storyboard-preview`, {
        mode,
        script,
        script_source: state.scriptSource,
        topic,
        tone: $("#fTone").value.trim() || "专业、自然、有感染力",
        duration: Number($("#fDuration").value || 30),
        extra: $("#fExtra").value.trim(),
        match_mode: $("#fMatchMode").value || "order",
      });
      if (state.project?.id !== pid) return;
      if (r.script) $("#fScript").value = r.script;
      state.scriptSource = r.script_source || "user";
      state.scriptLines = r.lines || [];
      renderScriptLines();
      const hint = r.directed_by_ai ? "· 已由 AI 导演识别画面并智能编排 ✨"
        : r.script_source === "llm" ? "· 已由 AI 生成 ✨"
        : r.script_source === "local" ? "· 本地模板生成"
        : "· 已按你的文字拆句";
      $("#scriptSourceHint").textContent = hint;
      // 同步刷新素材列表中新识别出的画面描述
      api("GET", `/api/projects/${pid}`).then((p) => {
        if (state.project?.id === pid) { state.project = p; renderAssets(); }
      }).catch(() => {});
      goStep(3);
    } catch (e) { toast(e.message, "err", 5000); }
    finally { btn.disabled = false; btn.textContent = "下一步：预览分镜 →"; }
  }

  function renderScriptLines() {
    const box = $("#scriptLines");
    const assets = visualAssets();
    const effOpts = [["kenburns", "平移"], ["zoom_in", "推进"], ["zoom_out", "拉远"], ["none", "静止"]];
    box.innerHTML = state.scriptLines.map((ln, i) => {
      const opts = assets.map((a, idx) =>
        `<option value="${esc(a.id)}" ${a.id === ln.asset_id ? "selected" : ""}>${idx + 1}. ${esc(a.name)}</option>`
      ).join("");
      const eopts = effOpts.map(([val, label]) =>
        `<option value="${val}" ${(ln.effect || "kenburns") === val ? "selected" : ""}>运镜：${label}</option>`
      ).join("");
      return `<div class="script-line" data-i="${i}">
        <div class="sl-thumb">
          ${ln.thumb_url ? `<img src="${esc(ln.thumb_url)}" alt="">` : ""}
          <span class="sl-room">镜 ${i + 1}</span>
        </div>
        <div class="sl-main">
          <div class="sl-head">
            <select class="sl-asset-sel" data-i="${i}">${opts}</select>
            <select class="sl-effect-sel" data-i="${i}">${eopts}</select>
            ${ln.reason ? `<span class="sl-reason">${esc(ln.reason)}</span>` : ""}
          </div>
          <textarea class="sl-text" data-i="${i}" rows="2" placeholder="这镜的口播文案（留空则不出镜）">${esc(ln.text || "")}</textarea>
        </div>
      </div>`;
    }).join("");
  }

  // ---------------- 步骤 4：生成视频 ----------------
  async function generate() {
    const pid = state.project?.id;
    if (!pid) return;
    if (!visualAssets().length) { goStep(1); return toast("请先上传图片或视频素材", "err"); }
    const lines = $$("#scriptLines .script-line").map((el, i) => ({
      asset_id: ($(".sl-asset-sel", el) || {}).value || state.scriptLines[i]?.asset_id,
      asset_start: Number(state.scriptLines[i]?.asset_start || 0),
      effect: ($(".sl-effect-sel", el) || {}).value || state.scriptLines[i]?.effect || "kenburns",
      transition: state.scriptLines[i]?.transition || "",
      text: ($(".sl-text", el) || {}).value?.trim() || "",
      title: state.scriptLines[i]?.title || "",
    })).filter((x) => x.text && x.asset_id);
    if (!lines.length) {
      goStep(state.scriptLines.length ? 3 : 2);
      return toast(state.scriptLines.length ? "至少保留一句口播文案" : "请先在第 2 步输入文字或生成文案", "err");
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
      const title = $("#fTitle").value.trim() || $("#fTopic").value.trim() || state.project.name || "精彩呈现";
      const subtitle = $("#fSubtitle").value.trim();
      const r = await api("POST", `/api/projects/${pid}/auto-build`, {
        script_lines: lines,
        script_source: state.scriptSource,
        orientation: state.orientation,
        voice: $("#fVoice").value,
        voice_rate: $("#fVoiceRate")?.value || "+0%",
        avatar: $("#fAvatar").checked,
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
      btn.disabled = false; btn.textContent = "🎬 立即生成视频";
      $("#progressStage").textContent = "生成失败"; $("#progressDetail").textContent = e.message;
      toast(e.message, "err", 5000);
    }
  }

  function pollJob(pid, jobId, variants = 1, quality = "standard") {
    clearInterval(state.jobTimer);
    let remixStarted = false;
    state.jobTimer = setInterval(async () => {
      if (state.project?.id !== pid) { clearInterval(state.jobTimer); return; }
      try {
        const job = await api("GET", `/api/jobs/${jobId}`);
        if (state.project?.id !== pid) { clearInterval(state.jobTimer); return; }
        const pct = Math.round((job.progress || 0) * 100);
        $("#progressFill").style.width = `${Math.max(1, pct)}%`;
        $("#progressStage").textContent = job.stage || "";
        $("#progressPct").textContent = `${pct}%`;
        $("#progressDetail").textContent = job.detail || "";
        if (job.status === "cancelled") {
          clearInterval(state.jobTimer);
          $("#btnCancelJob").classList.add("hidden");
          const btn = $("#btnGenerate"); btn.disabled = false; btn.textContent = "🎬 立即生成视频";
          $("#progressStage").textContent = "已取消";
          toast("已取消生成", "", 2500);
          return;
        }
        if (job.status === "done") {
          clearInterval(state.jobTimer);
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
        } else if (job.status === "error") {
          clearInterval(state.jobTimer);
          $("#btnCancelJob").classList.add("hidden");
          const btn = $("#btnGenerate"); btn.disabled = false; btn.textContent = "🎬 立即生成视频";
          $("#progressStage").textContent = "生成失败";
          $("#progressDetail").textContent = job.error || "";
          toast("生成失败：" + (job.error || "未知错误"), "err", 6000);
        }
      } catch (e) {
        clearInterval(state.jobTimer);
        toast("任务查询失败：" + e.message, "err");
      }
    }, 700);
  }

  function pollRemix(pid, jobId) {
    clearInterval(state.jobTimer);
    state.jobTimer = setInterval(async () => {
      if (state.project?.id !== pid) { clearInterval(state.jobTimer); return; }
      try {
        const job = await api("GET", `/api/jobs/${jobId}`);
        if (state.project?.id !== pid) { clearInterval(state.jobTimer); return; }
        const pct = Math.round((job.progress || 0) * 100);
        $("#progressFill").style.width = `${Math.max(1, pct)}%`;
        $("#progressStage").textContent = job.stage || "混剪中";
        $("#progressPct").textContent = `${pct}%`;
        $("#progressDetail").textContent = job.detail || "";
        if (job.status === "cancelled") {
          clearInterval(state.jobTimer);
          $("#btnCancelJob").classList.add("hidden");
          const btn = $("#btnGenerate"); btn.disabled = false; btn.textContent = "🎬 立即生成视频";
          $("#progressStage").textContent = "已取消混剪";
          toast("已取消混剪", "", 2500);
          return;
        }
        if (job.status === "done") {
          clearInterval(state.jobTimer);
          $("#btnCancelJob").classList.add("hidden");
          const variants = (job.result || {}).variants || [];
          state.project.settings = { ...(state.project.settings || {}), variants };
          await finishGenerate(pid);
        } else if (job.status === "error") {
          clearInterval(state.jobTimer);
          $("#btnCancelJob").classList.add("hidden");
          toast("混剪失败：" + (job.error || "未知错误"), "err", 6000);
          finishGenerate(pid);
        }
      } catch (e) { clearInterval(state.jobTimer); $("#btnCancelJob").classList.add("hidden"); toast(e.message, "err"); finishGenerate(pid); }
    }, 700);
  }

  async function finishGenerate(pid) {
    if (state.project?.id !== pid) return;
    const btn = $("#btnGenerate"); btn.disabled = false; btn.textContent = "🎬 立即生成视频";
    $("#progressStage").textContent = "✓ 生成完成";
    const keepVariants = (state.project.settings || {}).variants;
    const updated = await api("GET", `/api/projects/${pid}`);
    if (state.project?.id !== pid) return;
    state.project = updated;
    if (keepVariants && keepVariants.length) {
      state.project.settings = { ...(state.project.settings || {}), variants: keepVariants };
    }
    renderAssets(); renderResult();
    $("#resultCard").scrollIntoView({ behavior: "smooth", block: "start" });
    toast("视频已生成", "ok", 3200);
  }

  // ---------------- 设置 ----------------
  async function openSettings(focusClone = false) {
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
      const rh = $("#recordHint"); if (rh) rh.textContent = "";
      syncCloneKey();
      $("#settingsModal").classList.remove("hidden");
      if (focusClone) {
        const el = $("#cloneSection");
        if (el) el.scrollIntoView({ behavior: "smooth", block: "start" });
      }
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
    const cloneProv = $("#setCloneProvider")?.value || "fish";
    const cloneKey = $("#setCloneKey")?.value || "";
    const ttsBase = {
      engine: $("#setTtsEngine").value, azure_region: $("#setAzureRegion").value.trim(), azure_key: $("#setAzureKey").value,
      minimax_key: $("#setMinimaxKey").value, elevenlabs_key: $("#setElevenKey").value, siliconflow_key: $("#setSiliconKey").value,
      fish_key: $("#setFishKey").value, mimo_key: $("#setMimoKey").value,
      openai_base_url: $("#setTtsUrl").value.trim(), openai_api_key: $("#setTtsKey").value,
      openai_model: $("#setTtsModel").value.trim(),
    };
    if (cloneKey) {
      if (cloneProv === "elevenlabs") ttsBase.elevenlabs_key = cloneKey;
      else if (cloneProv === "mimo") ttsBase.mimo_key = cloneKey;
      else ttsBase.fish_key = cloneKey;
    }
    return {
      llm: { provider: $("#setLlmProvider").value, base_url: $("#setLlmUrl").value.trim(), api_key: $("#setLlmKey").value, model: $("#setLlmModel").value.trim() },
      vision: {
        enabled: $("#setVisionEnabled").checked,
        model: $("#setVisionModel").value.trim(),
        base_url: $("#setVisionUrl").value.trim(),
        api_key: $("#setVisionKey").value,
      },
      tts: ttsBase,
      stock: { pexels_key: $("#setPexelsKey").value, pixabay_key: $("#setPixabayKey").value },
      bgm: { auto: $("#setBgmAuto").checked, volume: parseFloat($("#setBgmVolume").value) || 0.15 },
    };
  }

  async function saveSettings() {
    try {
      await api("POST", "/api/settings", settingsPayload());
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
        tts: payload.tts,
      });
      if (r.ok) { new Audio(r.audio_url).play(); out.textContent = `✓ 成功（${r.duration.toFixed(1)}s）`; }
      else out.textContent = "✗ " + r.error;
    } catch (e) { out.textContent = "✗ " + e.message; }
  }

  // ---------------- 音色与声音克隆 ----------------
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
    // 克隆音色置顶，方便直接选用
    sel.innerHTML = (cloned.length ? `<optgroup label="★ 我的克隆音色">${cloned.map(opt).join("")}</optgroup>` : "")
      + `<optgroup label="中文神经语音（免费）">${zhEdge.map(opt).join("")}</optgroup>`
      + (mimo.length ? `<optgroup label="小米 MiMo 音色">${mimo.map(opt).join("")}</optgroup>` : "")
      + (other.length ? `<optgroup label="英文 / 离线系统语音">${other.map(opt).join("")}</optgroup>` : "");
    if (cur && state.voices.some((v) => v.id === cur)) sel.value = cur;
    const cp = $("#setCloneProvider");
    if (cp) cp.innerHTML = state.cloneProviders.map((p) => `<option value="${esc(p.id)}">${esc(p.name)}</option>`).join("");
    syncCloneKey();
    renderClonedList(cloned);
  }

  function syncCloneKey() {
    const prov = $("#setCloneProvider")?.value || "fish";
    const keyInput = $("#setCloneKey");
    if (!keyInput) return;
    const s = state.settings || {};
    const kmap = { elevenlabs: s.tts?.elevenlabs_key, fish: s.tts?.fish_key, mimo: s.tts?.mimo_key };
    const pmap = { elevenlabs: "ElevenLabs API Key", fish: "Fish Audio API Key", mimo: "小米 MiMo API Key" };
    const key = kmap[prov] || "";
    keyInput.value = key === "***" ? "***" : key;
    keyInput.placeholder = pmap[prov] || "API Key";
  }

  function renderClonedList(cloned) {
    const box = $("#clonedList");
    if (!box) return;
    box.innerHTML = cloned.length ? cloned.map((v) => `<div class="variant-item">
      <span>★ ${esc(v.name)} <span class="muted">${esc(v.provider || "")}</span></span>
      <div class="btn-row" style="margin-top:0">
        <button class="mini-btn" data-use-clone="${esc(v.id)}">选用</button>
        <button class="mini-btn" data-del-clone="${esc(v.id)}">删除</button>
      </div>
    </div>`).join("") : "";
  }

  // 浏览器直接录音（MediaRecorder），录完自动填入参考音频
  let recorder = null, recChunks = [], recTimer = null;
  async function toggleRecord() {
    const btn = $("#btnRecordVoice"), hint = $("#recordHint");
    if (recorder && recorder.state === "recording") {
      recorder.stop();
      return;
    }
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
      return toast("当前浏览器不支持录音，请改用「参考音频」上传文件", "err");
    }
    try {
      const stream = await navigator.mediaDevices.getUserMedia({ audio: { echoCancellation: true, noiseSuppression: true } });
      recChunks = [];
      recorder = new MediaRecorder(stream);
      recorder.ondataavailable = (e) => { if (e.data && e.data.size) recChunks.push(e.data); };
      recorder.onstop = () => {
        stream.getTracks().forEach((t) => t.stop());
        clearInterval(recTimer);
        btn.textContent = "● 开始录音";
        const blob = new Blob(recChunks, { type: recorder.mimeType || "audio/webm" });
        const file = new File([blob], "我的录音.webm", { type: blob.type });
        const dt = new DataTransfer();
        dt.items.add(file);
        $("#setCloneFile").files = dt.files;
        hint.textContent = `已录制 ${Math.round(blob.size / 1024)}KB，可点「上传并克隆音色」`;
        recorder = null;
      };
      recorder.start();
      btn.textContent = "■ 停止录音";
      let sec = 0;
      hint.textContent = "正在录音…请用平常的语气说一段话（10~30 秒）";
      recTimer = setInterval(() => { sec++; hint.textContent = `正在录音… ${sec} 秒（说 10~30 秒后点停止）`; }, 1000);
    } catch (e) {
      toast("无法访问麦克风：" + (e.message || e), "err", 4000);
    }
  }

  async function cloneVoice() {
    const f = $("#setCloneFile").files[0];
    if (!f) return toast("请先选择或录制一段人声录音（mp3/wav/m4a）", "err");
    const out = $("#cloneResult"); out.textContent = "上传中，正在克隆…";
    const btn = $("#btnCloneVoice"); btn.disabled = true;
    try {
      const prov = $("#setCloneProvider").value || "fish";
      const cloneKey = ($("#setCloneKey")?.value || "").trim();
      if (cloneKey && cloneKey !== "***") {
        const keyField = { elevenlabs: "elevenlabs_key", mimo: "mimo_key", fish: "fish_key" }[prov];
        if (keyField) await api("POST", "/api/settings", { tts: { [keyField]: cloneKey } });
      }
      const fd = new FormData();
      fd.append("file", f);
      fd.append("name", $("#setCloneName").value.trim() || "我的音色");
      fd.append("provider", prov);
      fd.append("text", $("#setCloneText").value.trim());
      const r = await api("POST", "/api/voices/clone", fd, true);
      out.textContent = `✓ 克隆成功：${r.voice.name}`;
      await refreshVoices(r.voice.id);
      saveScriptDraft();
      toast(`已克隆并选中音色「${r.voice.name}」，可直接生成视频`, "ok", 4000);
    } catch (e) { out.textContent = "✗ " + e.message; }
    finally { btn.disabled = false; }
  }

  // ---------------- 事件绑定 ----------------
  function bind() {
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

    $("#btnSettings").addEventListener("click", () => openSettings(false));
    $("#btnOpenClone").addEventListener("click", () => openSettings(true));
    $("#btnCloseSettings").addEventListener("click", () => $("#settingsModal").classList.add("hidden"));
    $("#btnCancelSettings").addEventListener("click", () => $("#settingsModal").classList.add("hidden"));
    $("#settingsModal").addEventListener("click", (e) => { if (e.target === $("#settingsModal")) $("#settingsModal").classList.add("hidden"); });
    document.addEventListener("keydown", (e) => { if (e.key === "Escape") $("#settingsModal").classList.add("hidden"); });
    $("#btnSaveSettings").addEventListener("click", saveSettings);
    $("#btnTestLlm").addEventListener("click", testLlm);
    $("#btnTestTts").addEventListener("click", testTts);
    $("#btnCloneVoice").addEventListener("click", cloneVoice);
    $("#btnRecordVoice").addEventListener("click", toggleRecord);
    $("#setLlmProvider").addEventListener("change", () => applyProviderPreset(true));
    $("#setCloneProvider").addEventListener("change", syncCloneKey);
    $("#clonedList").addEventListener("click", async (e) => {
      const useBtn = e.target.closest("[data-use-clone]");
      if (useBtn) {
        $("#fVoice").value = useBtn.dataset.useClone;
        saveScriptDraft();
        $("#settingsModal").classList.add("hidden");
        toast("已切换为该克隆音色", "ok");
        return;
      }
      const b = e.target.closest("[data-del-clone]");
      if (!b) return;
      if (!confirm("删除这个克隆音色？")) return;
      await api("DELETE", `/api/voices/cloned/${encodeURIComponent(b.dataset.delClone)}`);
      await refreshVoices();
      toast("已删除", "ok");
    });

    // 上传素材与 AI 视觉识别
    $("#btnDescribeAll").addEventListener("click", describeAllAssets);
    const dz = $("#dropzone"), fi = $("#fileInput");
    dz.addEventListener("click", () => fi.click());
    fi.addEventListener("change", () => { uploadFiles(fi.files); fi.value = ""; });
    dz.addEventListener("dragover", (e) => { e.preventDefault(); dz.classList.add("drag"); });
    dz.addEventListener("dragleave", () => dz.classList.remove("drag"));
    dz.addEventListener("drop", (e) => { e.preventDefault(); dz.classList.remove("drag"); uploadFiles(e.dataTransfer.files); });

    // 素材删除与拖拽排序
    $("#assetGrid").addEventListener("click", async (e) => {
      const del = e.target.closest("[data-del]");
      if (!del) return;
      if (!confirm("删除这个素材？")) return;
      await api("DELETE", `/api/projects/${state.project.id}/assets/${del.dataset.del}`);
      state.project = await api("GET", `/api/projects/${state.project.id}`);
      renderAssets();
      toast("已删除", "ok");
    });
    const grid = $("#assetGrid");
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
      const before = e.clientX < rect.left + rect.width / 2;
      grid.insertBefore(dragging, before ? over : over.nextSibling);
    });
    grid.addEventListener("drop", (e) => { e.preventDefault(); });

    // 在线素材
    $("#btnStockSearch").addEventListener("click", searchStock);
    $("#stockQuery").addEventListener("keydown", (e) => { if (e.key === "Enter") searchStock(); });
    $("#stockGrid").addEventListener("click", (e) => {
      const b = e.target.closest("[data-add]");
      if (b) addStockItem(Number(b.dataset.add));
    });

    // 步骤 2：文案模式 / 上传文字文件 / AI 生成 / 试听音色
    $$("#scriptModeToggle button").forEach((b) => b.addEventListener("click", () => setScriptMode(b.dataset.mode)));
    $("#btnUploadScript").addEventListener("click", () => $("#scriptFileInput").click());
    $("#scriptFileInput").addEventListener("change", (e) => { loadScriptFile(e.target.files[0]); e.target.value = ""; });
    $("#btnAiGenOnly").addEventListener("click", aiGenerateScriptOnly);
    $("#btnPreviewVoice").addEventListener("click", previewSelectedVoice);
    $("#fScript").addEventListener("input", () => { state.scriptSource = "user"; saveScriptDraft(); });
    $("#fTopic").addEventListener("input", saveScriptDraft);
    $("#fVoice").addEventListener("change", saveScriptDraft);
    $("#fVoiceRate")?.addEventListener("change", saveScriptDraft);

    // 方向
    $$("#orientationToggle button").forEach((b) => b.addEventListener("click", () => {
      state.orientation = b.dataset.value;
      $$("#orientationToggle button").forEach((x) => x.classList.toggle("active", x === b));
    }));

    // 步骤 3：切换分镜对应素材时实时更新缩略图
    $("#scriptLines").addEventListener("change", (e) => {
      const sel = e.target.closest(".sl-asset-sel");
      if (!sel) return;
      const idx = Number(sel.dataset.i);
      const aid = sel.value;
      const asset = visualAssets().find((a) => a.id === aid);
      if (state.scriptLines[idx] && asset) {
        state.scriptLines[idx].asset_id = aid;
        state.scriptLines[idx].asset_start = 0.0;
        state.scriptLines[idx].thumb_url = asset.thumb_url || null;
        const card = sel.closest(".script-line");
        const thumb = $(".sl-thumb", card);
        if (thumb) {
          let img = thumb.querySelector("img");
          if (asset.thumb_url) {
            if (!img) { img = document.createElement("img"); thumb.prepend(img); }
            img.src = asset.thumb_url;
          } else if (img) {
            img.remove();
          }
        }
      }
    });

    // 步骤导航按钮
    $("#btnNext1").addEventListener("click", () => {
      if (!visualAssets().length) return toast("请先上传至少一张图片或视频", "err");
      goStep(2);
    });
    $("#btnBack2").addEventListener("click", () => goStep(1));
    $("#btnNext2").addEventListener("click", previewStoryboard);
    $("#btnBack3").addEventListener("click", () => goStep(2));
    $("#btnNext3").addEventListener("click", () => {
      const lines = $$("#scriptLines .sl-text").map((t) => t.value.trim()).filter(Boolean);
      if (!lines.length) return toast("至少保留一句口播文案", "err");
      goStep(4);
    });
    $("#btnBack4").addEventListener("click", () => goStep(3));
    $("#btnReGenScript").addEventListener("click", previewStoryboard);
    $("#btnGenerate").addEventListener("click", generate);
    $("#btnRegenerate").addEventListener("click", generate);
    $("#btnCancelJob").addEventListener("click", async () => {
      if (!state.jobId) return;
      try { await api("POST", `/api/jobs/${state.jobId}/cancel`, {}); toast("正在取消…", "", 1500); }
      catch (e) { toast(e.message, "err"); }
    });
    $$(".step-chip").forEach((c) => c.addEventListener("click", () => {
      const n = Number(c.dataset.step);
      if (n >= 3 && !state.scriptLines.length) {
        if (!visualAssets().length) return toast("请先上传图片或视频素材", "err");
        return toast("请先在第 2 步点「下一步：预览分镜」", "");
      }
      goStep(n);
    }));
  }

  async function init() {
    bind();
    try {
      await refreshVoices();
      await loadProjects();
      goStep(1);
    } catch (e) { toast("初始化失败：" + e.message, "err", 6000); }
  }
  init();
})();
