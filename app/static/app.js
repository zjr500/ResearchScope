const USER_API_STORAGE_KEY = "zotero_research_user_api_cfg_v1";

const state = {
  topics: [],
  currentTopicId: null,
  libraryView: "topic", // "topic" | "notes" | "history"
  papers: [],
  selectedPaperIds: new Set(),
  folder: { results: {}, paperCount: null, paperTitles: new Map() },
  inspectorId: null,
  inspectorPaper: null,
  readers: new Map(),
  reader: null,
  readerRequest: 0,
  listRequest: 0,
  topicsRequest: 0,
  searchTimer: null,
  notesSearchTimer: null,
  uploading: false,
  editingTopicMode: false,
  creatingParentId: null,
  movingPaperId: null,
  pollTimer: null,
  pdfjsPromise: null,
  activePdfSelection: null,
  globalNotes: [],
  selectedGlobalNoteId: null,
  editingGlobalNote: null, // null | { mode: "create"|"edit", note: ... }
  notesMode: "manage", // "manage" | "qa"
  notesQaPending: false,
  notesQaResultHtml: "",
  readerNotes: [],
  editingReaderNote: null,
  savablePayloads: new Map(),
  savableSeq: 0,
};

const el = (id) => document.getElementById(id);
const parseLabels = {
  completed: "已解析",
  partial: "部分完成",
  processing: "解析中",
  pending: "待解析",
  failed: "解析失败",
};
const isParsing = (paper) => ["pending", "processing"].includes(paper.parse_status);

function getLocalUserApiConfig() {
  try {
    const raw = localStorage.getItem(USER_API_STORAGE_KEY);
    return raw ? JSON.parse(raw) : {};
  } catch (_) {
    return {};
  }
}

function maskKeyLocal(k) {
  if (!k) return "";
  if (k.length <= 8) return "*".repeat(k.length);
  return `${k.slice(0, 4)}****${k.slice(-4)}`;
}

const FIELD_LABELS = {
  research_problem: "Research Problem | 研究问题",
  motivation: "Motivation | 研究动机",
  core_method: "Core Method | 核心方法",
  innovation: "Innovation | 创新点",
  architecture: "Architecture | 模型架构",
  dataset: "Dataset | 数据集",
  evaluation: "Evaluation | 评价指标及实验结果",
  advantages: "Advantages | 方法优势",
  limitations: "Limitations | 局限性",
};

function escapeHtml(str) {
  return String(str ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

const jsArg = (value) => escapeHtml(JSON.stringify(value));
const postJson = (url, body) => apiFetch(url, {
  method: "POST",
  headers: { "Content-Type": "application/json" },
  body: JSON.stringify(body),
});

async function performAction(action, failureLabel, button) {
  if (button?.disabled) return;
  if (button) button.disabled = true;
  try {
    await action();
  } catch (err) {
    showToast(`${failureLabel}：${err.message}`);
  } finally {
    if (button) button.disabled = false;
  }
}

function showToast(msg) {
  const modal = document.querySelector("dialog[open]");
  if (modal) {
    let status = modal.querySelector(".dialog-status");
    if (!status) {
      status = document.createElement("p");
      status.className = "notice-bar dialog-status";
      status.setAttribute("role", "status");
      modal.querySelector(".modal-box").append(status);
    }
    status.textContent = msg;
    status.scrollIntoView({ block: "nearest" });
    return;
  }
  const toast = el("toast");
  toast.textContent = msg;
  toast.style.display = "block";
  clearTimeout(showToast._t);
  showToast._t = setTimeout(() => {
    toast.style.display = "none";
  }, 3200);
}

async function apiFetch(url, options = {}) {
  const userCfg = getLocalUserApiConfig();
  const headers = new Headers(options.headers || {});
  if (userCfg.apiKey) headers.set("X-User-Api-Key", userCfg.apiKey);
  if (userCfg.openaiBaseUrl) headers.set("X-User-Openai-Base-Url", userCfg.openaiBaseUrl);
  if (userCfg.vlmModel) headers.set("X-User-Vlm-Model", userCfg.vlmModel);
  if (userCfg.llmModel) headers.set("X-User-Llm-Model", userCfg.llmModel);
  if (userCfg.dashscopeUrl) headers.set("X-User-Dashscope-Url", userCfg.dashscopeUrl);
  if (userCfg.embModel) headers.set("X-User-Embedding-Model", userCfg.embModel);

  const res = await fetch(url, { ...options, headers });
  if (!res.ok) {
    let detail = `请求失败 (${res.status})`;
    try {
      const err = await res.json();
      if (typeof err.detail === "string") detail = err.detail;
      else if (Array.isArray(err.detail)) detail = err.detail.map((item) => item.msg).join("；");
    } catch (err) {
      if (!(err instanceof SyntaxError)) throw err;
    }
    throw new Error(detail);
  }
  return res.json();
}

function openModal(id) {
  el(id).querySelector(".dialog-status")?.remove();
  el(id).showModal();
}

function closeModal(id) {
  el(id).close();
}

// ==================== 初始化、个人 API Key (BYOK) 与 Agent 提示词预览 ====================

async function refreshApiSettings() {
  const defaults = await apiFetch("/api/settings");
  const localCfg = getLocalUserApiConfig();
  const status = el("apiStatusText");
  status.classList.toggle("ready", Boolean(localCfg.apiKey || defaults.has_api_key));

  if (localCfg.apiKey) {
    status.textContent = "使用个人 API";
  } else if (defaults.has_api_key) {
    status.textContent = "使用服务器 API";
  } else {
    status.textContent = "本地演示模式";
  }

  document.getElementById("cfgCurrentKeyHint").textContent = localCfg.apiKey
    ? `当前浏览器已存你的个人密钥：${maskKeyLocal(localCfg.apiKey)}`
    : "尚未输入你的个人密钥；输入后仅保存在你自己的浏览器本地";
  document.getElementById("cfgOpenaiBaseUrl").value = localCfg.openaiBaseUrl || defaults.default_openai_base_url;
  document.getElementById("cfgVlmModel").value = localCfg.vlmModel || defaults.default_vlm_model_name;
  document.getElementById("cfgLlmModel").value = localCfg.llmModel || defaults.default_llm_model_name;
  document.getElementById("cfgDashscopeUrl").value = localCfg.dashscopeUrl || defaults.default_dashscope_base_http_api_url;
  document.getElementById("cfgEmbModel").value = localCfg.embModel || defaults.default_embedding_model_name;
}

async function openApiModal() {
  await performAction(async () => {
    el("cfgApiKey").value = getLocalUserApiConfig().apiKey || "";
    await refreshApiSettings();
    openModal("apiModal");
  }, "无法读取 API 设置");
}

function saveUserApiSettings() {
  const keyVal = document.getElementById("cfgApiKey").value.trim();
  if (!keyVal) {
    showToast("请输入你自己的 API Key（若需清空请点击左侧「清除本地 Key」）");
    return;
  }
  const newCfg = {
    apiKey: keyVal,
    openaiBaseUrl: document.getElementById("cfgOpenaiBaseUrl").value.trim(),
    vlmModel: document.getElementById("cfgVlmModel").value.trim(),
    llmModel: document.getElementById("cfgLlmModel").value.trim(),
    dashscopeUrl: document.getElementById("cfgDashscopeUrl").value.trim(),
    embModel: document.getElementById("cfgEmbModel").value.trim(),
  };
  localStorage.setItem(USER_API_STORAGE_KEY, JSON.stringify(newCfg));
  performAction(refreshApiSettings, "无法刷新 API 状态");
  closeModal("apiModal");
  showToast("个人 API Key 已保存在本地浏览器，后续所有任务自动使用你的 Key");
}

async function verifyUserApiKeyOnline() {
  const keyVal = document.getElementById("cfgApiKey").value.trim();
  if (!keyVal) {
    showToast("请先输入你的个人 API Key 再测试");
    return;
  }
  showToast("正在验证你的 API Key 连通性...");
  try {
    const res = await apiFetch("/api/settings/verify-key", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        api_key: keyVal,
        openai_base_url: document.getElementById("cfgOpenaiBaseUrl").value.trim(),
        vlm_model_name: document.getElementById("cfgVlmModel").value.trim(),
        llm_model_name: document.getElementById("cfgLlmModel").value.trim(),
        dashscope_base_http_api_url: document.getElementById("cfgDashscopeUrl").value.trim(),
        embedding_model_name: document.getElementById("cfgEmbModel").value.trim(),
      }),
    });
    showToast(res.message);
  } catch (err) {
    showToast(`校验失败：${err.message}`);
  }
}

function clearUserApiKey() {
  localStorage.removeItem(USER_API_STORAGE_KEY);
  document.getElementById("cfgApiKey").value = "";
  performAction(refreshApiSettings, "无法刷新 API 状态");
  closeModal("apiModal");
  showToast("已清除本地个人 API Key");
}

async function openPromptsModal() {
  await performAction(loadPromptsModal, "无法加载提示词与工具");
}

async function loadPromptsModal() {
  const data = await apiFetch("/api/prompts");
  const prompts = data.prompts || [];
  const tools = data.tools || [];
  const body = document.getElementById("promptsCatalogBody");

  const toolsHtml = `
    <div class="semantic-item">
      <div class="semantic-label">可用工具</div>
      ${tools
        .map(
          (t) =>
            `<p><code>tools/${escapeHtml(t.name)}</code>：${escapeHtml(t.description)}</p>`
        )
        .join("")}
    </div>
  `;

  const promptsHtml = prompts
    .map(
      (p) => `
      <div class="semantic-item">
        <div class="semantic-item-head">
          <span class="semantic-label">prompts/${escapeHtml(p.rel_path)}</span>
          <span class="tag">${escapeHtml(p.id)}</span>
        </div>
        <div style="font-size:12.5px;color:#475569;margin-bottom:6px;">职责：${escapeHtml(p.purpose)}</div>
        <pre class="code-block">${escapeHtml(p.content)}</pre>
      </div>
    `
    )
    .join("");

  body.innerHTML = toolsHtml + promptsHtml;
  openModal("promptsModal");
}

function openImageLightbox(imgUrl, titleText) {
  document.getElementById("lightboxTitle").textContent = titleText || "论文核心主图预览";
  document.getElementById("lightboxImg").src = imgUrl;
  openModal("imgLightboxModal");
}

// ==================== 研究专题树与左侧全局导航 ====================

function buildFolderTreeHtml(parentId = null, depth = 0) {
  const children = state.topics.filter((t) => (t.parent_id ?? null) === parentId);
  return children
    .map((t) => {
      const isCurrent = state.libraryView === "topic" && t.id === state.currentTopicId;
      return `
        <button class="folder-row" style="--depth:${depth};" ${isCurrent ? 'aria-current="true"' : ""}
                data-folder-id="${t.id}" onclick="selectTopic(${t.id})">
          <span class="folder-name" title="${escapeHtml(t.name)}">${escapeHtml(t.name)}</span>
          <span class="folder-count">${t.paper_count}<span class="sr-only"> 篇</span></span>
        </button>
        ${buildFolderTreeHtml(t.id, depth + 1)}
      `;
    })
    .join("");
}

function syncTopicSelectOptions() {
  const optionsHtml = state.topics
    .map((t) => `<option value="${t.id}">${escapeHtml(folderPath(t.id).replace(/^文献库 \/ /, ""))}</option>`)
    .join("");
  for (const [selId, emptyLabel] of [
    ["notesTopicFilter", "全部研究专题"],
    ["notesQaTopicSelect", "全部个人笔记"],
    ["historyTopicFilter", "全部研究专题"],
  ]) {
    const sel = el(selId);
    if (!sel) continue;
    const prev = sel.value;
    sel.innerHTML = `<option value="">${emptyLabel}</option>${optionsHtml}`;
    if (prev && state.topics.some((t) => String(t.id) === prev)) sel.value = prev;
  }
}

async function refreshTotalNotesBadge() {
  try {
    const allNotes = await apiFetch("/api/notes");
    const badge = el("totalNotesCountBadge");
    if (badge) badge.textContent = String(allNotes.length);
  } catch (_) {}
}

async function loadTopics(preferredId) {
  const request = ++state.topicsRequest;
  const topics = await apiFetch("/api/topics");
  if (request !== state.topicsRequest) return;
  state.topics = topics;
  const candidate = preferredId ?? state.currentTopicId;
  const nextId = topics.some((topic) => topic.id === candidate) ? candidate : topics[0]?.id ?? null;
  if (state.currentTopicId !== nextId) resetFolder(nextId);
  el("libraryStatus").hidden = true;
  el("libraryOnboarding").hidden = Boolean(nextId);
  syncTopicSelectOptions();
  renderFolderNavigation();
  refreshTotalNotesBadge();
  if (state.libraryView === "notes") {
    await loadGlobalNotes();
  } else if (state.libraryView === "history") {
    await loadQaHistory();
  } else {
    await loadPapers();
  }
}

function folderPath(id) {
  const names = ["文献库"];
  const ancestors = [];
  for (let topic = state.topics.find((t) => t.id === id); topic; topic = state.topics.find((t) => t.id === topic.parent_id)) {
    ancestors.unshift(topic.name);
  }
  return names.concat(ancestors).join(" / ");
}

function renderFolderNavigation() {
  const topic = state.topics.find((t) => t.id === state.currentTopicId);
  el("topicList").innerHTML = buildFolderTreeHtml();

  const notesBtn = el("navPersonalNotesBtn");
  const histBtn = el("navQaHistoryBtn");
  if (notesBtn) {
    if (state.libraryView === "notes") notesBtn.setAttribute("aria-current", "true");
    else notesBtn.removeAttribute("aria-current");
  }
  if (histBtn) {
    if (state.libraryView === "history") histBtn.setAttribute("aria-current", "true");
    else histBtn.removeAttribute("aria-current");
  }

  const isTopicView = state.libraryView === "topic";
  el("emptyLibraryState").style.display = isTopicView && !topic ? "flex" : "none";
  el("activeFolderStage").style.display = isTopicView && topic ? "flex" : "none";
  el("notesStage").style.display = state.libraryView === "notes" ? "flex" : "none";
  el("historyStage").style.display = state.libraryView === "history" ? "flex" : "none";

  if (!topic) return;
  el("folderPath").textContent = topic.parent_id ? folderPath(topic.parent_id) : "文献库";
  el("currentFolderTitle").textContent = topic.name;
  const noteMeta = typeof topic.note_count === "number" ? `${topic.note_count} 条笔记` : "";
  el("currentFolderMeta").textContent = [
    `${topic.paper_count} 篇论文`, noteMeta, topic.research_focus, topic.description,
  ].filter(Boolean).join(" · ");
}

async function selectTopic(topicId) {
  const topicChanged = state.currentTopicId !== topicId;
  state.libraryView = "topic";
  if (topicChanged) {
    resetFolder(topicId);
  }
  renderFolderNavigation();
  el("topicList").querySelector(`[data-folder-id="${topicId}"]`)?.focus();
  if (topicChanged || state.folder.paperCount === null) {
    await loadPapers();
  }
}

async function openPersonalNotesStage(topicId = null) {
  if (state.reader) activateLibraryTab(false);
  state.libraryView = "notes";
  if (topicId !== null && topicId !== undefined) {
    el("notesTopicFilter").value = String(topicId);
    el("notesQaTopicSelect").value = String(topicId);
  }
  renderFolderNavigation();
  await loadGlobalNotes();
}

async function openQaHistoryStage() {
  if (state.reader) activateLibraryTab(false);
  state.libraryView = "history";
  renderFolderNavigation();
  await loadQaHistory();
}

function resetFolder(topicId) {
  clearTimeout(state.searchTimer);
  clearTimeout(state.pollTimer);
  state.readerRequest++;
  state.currentTopicId = topicId;
  state.folder = { results: {}, paperCount: null, paperTitles: new Map() };
  state.papers = [];
  state.selectedPaperIds.clear();
  el("paperSearchInput").value = "";
  el("compareFocusInput").value = "";
  el("folderQaInput").value = "";
  el("compareScopeSelect").value = "topic";
  el("folderQaScopeSelect").value = "topic";
  el("paperTableContainer").innerHTML = resultNote("正在加载论文…");
  closeInspector(false);
  syncResult("compare");
  syncResult("folderQa");
  switchFolderMode("list");
  updateSelectedHint();
}

function switchFolderMode(mode) {
  document.querySelectorAll("[data-fmode]").forEach((button) => setCurrent(button, button.dataset.fmode === mode, "aria-pressed"));
  el("activeFolderStage").querySelectorAll(".folder-subview").forEach((panel) => panel.classList.toggle("active", panel.id === `fmode-${mode}`));
  updateAnalysisActions();
}

function openTopicModal(isEdit = false) {
  state.editingTopicMode = isEdit;
  state.creatingParentId = null;
  document.getElementById("topicModalTitle").textContent = isEdit ? "编辑领域文件夹" : "新建顶层领域文件夹";
  if (isEdit && state.currentTopicId) {
    const cur = state.topics.find((t) => t.id === state.currentTopicId);
    document.getElementById("topicNameInput").value = cur?.name || "";
    document.getElementById("topicFocusInput").value = cur?.research_focus || "";
    document.getElementById("topicDescInput").value = cur?.description || "";
  } else {
    document.getElementById("topicNameInput").value = "";
    document.getElementById("topicFocusInput").value = "";
    document.getElementById("topicDescInput").value = "";
  }
  openModal("topicModal");
}

function openSubFolderModal() {
  if (!state.currentTopicId) return;
  const cur = state.topics.find((t) => t.id === state.currentTopicId);
  state.editingTopicMode = false;
  state.creatingParentId = state.currentTopicId;
  document.getElementById("topicModalTitle").textContent = `在「${cur?.name || ""}」下新建子文件夹`;
  document.getElementById("topicNameInput").value = "";
  document.getElementById("topicFocusInput").value = "";
  document.getElementById("topicDescInput").value = "";
  openModal("topicModal");
}

async function submitTopicForm() {
  const name = document.getElementById("topicNameInput").value.trim();
  const research_focus = document.getElementById("topicFocusInput").value.trim();
  const description = document.getElementById("topicDescInput").value.trim();
  if (!name) {
    showToast("请填写文件夹名称");
    return;
  }
  if (state.editingTopicMode && state.currentTopicId) {
    await apiFetch(`/api/topics/${state.currentTopicId}`, {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ name, research_focus, description }),
    });
    closeModal("topicModal");
    showToast("文件夹信息已更新");
  } else {
    const created = await apiFetch("/api/topics", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        name,
        parent_id: state.creatingParentId,
        research_focus,
        description,
        tags: [],
      }),
    });
    closeModal("topicModal");
    showToast("文件夹已创建");
    await loadTopics(created.id);
    return;
  }
  await loadTopics();
}

async function deleteCurrentTopic() {
  if (!state.currentTopicId) return;
  if (!confirm("确定删除该文件夹及其内部所有论文 PDF、主图与笔记数据吗？此操作不可恢复。")) return;
  const topicId = state.currentTopicId;
  const removed = new Set([topicId]);
  for (const id of removed) {
    state.topics.filter((topic) => topic.parent_id === id).forEach((topic) => removed.add(topic.id));
  }
  await apiFetch(`/api/topics/${topicId}`, { method: "DELETE" });
  for (const [id, reader] of state.readers) {
    if (removed.has(reader.paper.folder_id)) state.readers.delete(id);
  }
  renderDocTabs();
  showToast("文件夹及其内部数据已清理");
  await loadTopics();
}

// ==================== 文献上传、列表与状态轮询 ====================

function updateSelectedHint() {
  const count = state.selectedPaperIds.size;
  const hiddenCount = count - state.papers.filter((p) => state.selectedPaperIds.has(p.id)).length;
  el("selectedCountHint").textContent = count
    ? `已勾选 ${count} 篇${hiddenCount ? `（${hiddenCount} 篇未显示）` : ""}`
    : "勾选论文以限定分析范围";
  el("clearSelectionBtn").hidden = count === 0;
  el("compareSelectedQuickBtn").hidden = count < 2;
  updateAnalysisActions();
}

function searchPapers() {
  clearTimeout(state.searchTimer);
  state.listRequest++;
  state.searchTimer = setTimeout(loadPapers, 200);
}

async function loadPapers() {
  const topicId = state.currentTopicId;
  if (!topicId) return;
  const request = ++state.listRequest;
  const keyword = el("paperSearchInput").value.trim();
  const url = `/api/papers?topic_id=${topicId}`;
  const isCurrent = () => request === state.listRequest && topicId === state.currentTopicId;
  clearTimeout(state.pollTimer);
  try {
    const [papers, filtered] = await Promise.all([
      apiFetch(url),
      keyword ? apiFetch(`${url}&keyword=${encodeURIComponent(keyword)}`) : null,
    ]);
    if (!isCurrent()) return;
    const byId = new Map(papers.map((paper) => [paper.id, paper]));
    state.folder.paperCount = papers.length;
    state.folder.paperTitles = new Map(papers.map((paper) => [paper.id, paper.title]));
    for (const id of state.selectedPaperIds) {
      if (!byId.has(id)) state.selectedPaperIds.delete(id);
    }
    if (state.inspectorId && !byId.has(state.inspectorId)) closeInspector(false);
    state.papers = filtered ?? papers;
    renderPaperList(keyword);
    updateSelectedHint();

    if (papers.some(isParsing)) state.pollTimer = setTimeout(loadPapers, 2200);
    const inspectorRow = byId.get(state.inspectorId);
    if (inspectorRow && state.inspectorPaper && paperChanged(state.inspectorPaper, inspectorRow)) {
      await inspectPaper(inspectorRow.id, true);
    }
    if (!isCurrent()) return;
    for (const reader of state.readers.values()) {
      const row = byId.get(reader.paper.id);
      if (row && paperChanged(reader.paper, row)) {
        await refreshReader(reader);
        if (!isCurrent()) return;
      }
    }
  } catch (err) {
    if (isCurrent()) {
      if (state.folder.paperCount === null) {
        el("paperTableContainer").innerHTML = `${resultNote(`无法加载论文：${err.message}`, true)}
          <button class="btn retry-button" onclick="loadPapers()">重试</button>`;
      } else {
        showToast(`无法刷新论文列表：${err.message}`);
      }
    }
  }
}

function paperChanged(detail, row) {
  return detail.updated_at !== row.updated_at || detail.parse_status !== row.parse_status
    || detail.parse_progress !== row.parse_progress;
}

function parseStatus(paper) {
  const style = { completed: "ok", partial: "warn", processing: "warn", failed: "err" };
  return `<span class="tag tag-${style[paper.parse_status] || "neutral"}">${escapeHtml(parseLabels[paper.parse_status] || paper.parse_status)}</span>`;
}

function renderPaperList(keyword = el("paperSearchInput").value.trim()) {
  const container = el("paperTableContainer");
  if (!state.papers.length) {
    container.innerHTML = keyword
      ? `<div class="blank-slate"><h2>没有找到匹配的论文</h2><p>可换个关键词，或清除筛选查看全部论文。</p><button class="btn" onclick="clearPaperSearch()">清除筛选</button></div>`
      : `<div class="blank-slate"><h2>文件夹里还没有论文</h2><p>上传 PDF 后即可打开阅读。解析完成后，可查看摘要和原文文本。</p><button class="btn btn-primary" ${state.uploading ? "disabled" : ""} onclick="el('pdfUploadInput').click()">上传 PDF</button></div>`;
    return;
  }

  const focusedId = container.contains(document.activeElement) ? document.activeElement.id : "";
  container.innerHTML = `
    <table class="zotero-table" aria-label="文件夹文献">
      <thead><tr>
        <th scope="col" class="check-column"><input id="checkVisible" type="checkbox" aria-label="勾选或取消勾选当前显示的论文" onchange="toggleSelectAllPapers(event.target.checked)" /></th>
        <th scope="col">标题与作者</th><th scope="col">年份</th><th scope="col">解析状态</th><th scope="col"><span class="sr-only">操作</span></th>
      </tr></thead>
      <tbody>${state.papers.map((p) => `
        <tr data-paper-id="${p.id}" class="${p.id === state.inspectorId ? "selected" : ""}"
            onclick="inspectPaper(${p.id})" ondblclick="if (!event.target.closest('button,input')) openPaperDetail(${p.id})">
          <td class="check-column"><input id="checkPaper${p.id}" type="checkbox" aria-label="勾选 ${escapeHtml(p.title)}"
            ${state.selectedPaperIds.has(p.id) ? "checked" : ""} onclick="event.stopPropagation()" onchange="togglePaperCheck(event.target.checked, ${p.id})" /></td>
          <td><button id="inspectPaper${p.id}" class="paper-title-button" title="${escapeHtml(p.title)}" onclick="event.stopPropagation(); inspectPaper(${p.id})">${escapeHtml(p.title)}</button>
            <div class="paper-authors">${escapeHtml(p.authors || p.file_name)}</div></td>
          <td>${escapeHtml(p.year || "—")}</td>
          <td>${parseStatus(p)}</td>
          <td><button id="readPaper${p.id}" class="text-link-btn read-link" onclick="event.stopPropagation(); openPaperDetail(${p.id})">阅读</button></td>
        </tr>`).join("")}</tbody>
    </table>`;
  updateTableSelection();
  renderInspectorSelection();
  if (focusedId) el(focusedId)?.focus({ preventScroll: true });
}

function clearPaperSearch() {
  el("paperSearchInput").value = "";
  el("paperSearchInput").focus();
  searchPapers();
}

function updateTableSelection() {
  const header = el("checkVisible");
  if (!header) return;
  const count = state.papers.filter((p) => state.selectedPaperIds.has(p.id)).length;
  header.checked = count === state.papers.length;
  header.indeterminate = count > 0 && !header.checked;
  for (const paper of state.papers) {
    el(`checkPaper${paper.id}`).checked = state.selectedPaperIds.has(paper.id);
  }
}

function togglePaperCheck(checked, paperId) {
  if (checked) state.selectedPaperIds.add(paperId);
  else state.selectedPaperIds.delete(paperId);
  updateTableSelection();
  updateSelectedHint();
}

function toggleSelectAllPapers(checked) {
  state.papers.forEach((p) => {
    if (checked) state.selectedPaperIds.add(p.id);
    else state.selectedPaperIds.delete(p.id);
  });
  updateTableSelection();
  updateSelectedHint();
}

function clearPaperSelection() {
  state.selectedPaperIds.clear();
  updateTableSelection();
  updateSelectedHint();
  el("checkVisible")?.focus();
}

function jumpToCompareSelected() {
  el("compareScopeSelect").value = "selected";
  switchFolderMode("compare");
  el("compareScopeSelect").focus();
}

function renderInspectorSelection() {
  const visible = state.inspectorId !== null;
  el("paperInspector").style.display = visible ? "flex" : "none";
  el("itemsMasterDetail").classList.toggle("no-selection", !visible);
  document.querySelectorAll("[data-paper-id]").forEach((row) => {
    const active = Number(row.dataset.paperId) === state.inspectorId;
    row.classList.toggle("selected", active);
    row.querySelector(".paper-title-button").setAttribute("aria-expanded", String(active));
  });
}

function closeInspector(restoreFocus = true) {
  const id = state.inspectorId;
  state.inspectorId = null;
  state.inspectorPaper = null;
  renderInspectorSelection();
  if (restoreFocus && id) el(`inspectPaper${id}`)?.focus();
}

async function inspectPaper(paperId, refresh = false) {
  const folder = state.folder;
  if (!refresh && state.inspectorId === paperId && state.inspectorPaper) return;
  if (state.inspectorId !== paperId) {
    state.inspectorId = paperId;
    state.inspectorPaper = null;
    el("paperInspectorBody").innerHTML = resultNote("正在加载详情…");
    renderInspectorSelection();
    if (matchMedia("(max-width: 840px)").matches) el("paperInspector").scrollIntoView({ block: "nearest" });
  }
  const request = {};
  state.inspectorRequest = request;
  const isCurrent = () => folder === state.folder && state.inspectorId === paperId && state.inspectorRequest === request;
  try {
    const p = await apiFetch(`/api/papers/${paperId}`);
    if (!isCurrent()) return;
    state.inspectorPaper = p;
    const mf = p.main_figure || {};
    const mfUrl = mf.has_main_figure && mf.image_url ? `${mf.image_url}?t=${encodeURIComponent(p.updated_at || "")}` : "";
    const mfMeta = [mf.label, mf.page_num ? `第 ${mf.page_num} 页` : ""].filter(Boolean).join(" · ");
    const mainFigureHtml = mfUrl
      ? `<div class="kv-block">
          <span class="kv-label">核心主图${mfMeta ? `（${escapeHtml(mfMeta)}）` : ""}</span>
          <div class="inspector-main-figure">
            <button class="figure-preview" aria-label="放大查看核心主图" onclick="openImageLightbox(${jsArg(mfUrl)}, ${jsArg(p.title + " - 核心主图")})">
              <img class="inspector-main-figure-img" src="${escapeHtml(mfUrl)}" alt="论文核心主图" />
            </button>
            ${mf.caption ? `<div class="inspector-figure-caption">${escapeHtml(mf.caption)}</div>` : ""}
          </div>
        </div>`
      : "";
    el("paperInspectorBody").innerHTML = `
      <h2>${escapeHtml(p.title)}</h2>
      <button class="btn btn-primary" onclick="openPaperDetail(${p.id})">打开阅读</button>
      <div class="kv-block"><span class="kv-label">作者</span><span>${escapeHtml(p.authors || "未知")}</span></div>
      <div class="kv-block"><span class="kv-label">出版信息</span><span>${escapeHtml([p.year, p.venue, `${p.page_count} 页`].filter(Boolean).join(" · "))}</span></div>
      <div class="kv-block"><span class="kv-label">解析状态</span><div>${parseStatus(p)}</div>
        ${p.parse_error ? `<span class="error-text">${escapeHtml(p.parse_error)}</span>` : ""}</div>
      ${mainFigureHtml}
      ${p.abstract ? `<div class="kv-block"><span class="kv-label">摘要</span><div class="prose-text">${escapeHtml(p.abstract)}</div></div>` : ""}
      <div class="inspector-actions action-group">
        <button class="btn btn-sm" onclick="openMovePaperModal(${p.id})">移动</button>
        <button class="btn btn-sm" ${isParsing(p) ? "disabled" : ""} onclick="performAction(() => triggerPaperParse(${p.id}), '重新解析失败', this)">重新解析</button>
        <button class="btn btn-sm btn-danger-text" onclick="performAction(() => deletePaperForever(${p.id}), '删除论文失败', this)">删除论文</button>
      </div>`;
  } catch (err) {
    if (isCurrent()) {
      el("paperInspectorBody").innerHTML = `${resultNote(`无法加载详情：${err.message}`, true)}
        <button class="btn" onclick="inspectPaper(${paperId})">重试</button>`;
    }
  }
}

function openMovePaperModal(paperId) {
  const paper = state.inspectorPaper;
  const others = state.topics.filter((t) => t.id !== paper?.folder_id);
  if (!others.length) {
    showToast("请先创建另一个文件夹作为移动目标");
    return;
  }
  state.movingPaperId = paperId;
  el("moveTargetFolderSelect").innerHTML = others
    .map((t) => `<option value="${t.id}">${escapeHtml(folderPath(t.id))}</option>`)
    .join("");
  openModal("movePaperModal");
}

async function confirmMovePaper() {
  const paperId = state.movingPaperId;
  const targetId = Number(el("moveTargetFolderSelect").value);
  const res = await postJson(`/api/papers/${paperId}/move`, { target_folder_id: targetId });
  const reader = state.readers.get(paperId);
  if (reader) reader.paper = res.paper;
  if (state.inspectorId === paperId) closeInspector();
  state.selectedPaperIds.delete(paperId);
  closeModal("movePaperModal");
  showToast("论文已移动到目标文件夹");
  await loadTopics();
}

async function handlePdfUpload(event) {
  const topicId = state.currentTopicId;
  const files = Array.from(event.target.files);
  event.target.value = "";
  if (!files.length) return;
  if (!topicId || state.uploading) {
    showToast("请选择文件夹，并等待当前上传完成");
    return;
  }
  state.uploading = true;
  el("pdfUploadBtn").disabled = true;
  el("pdfUploadBtn").textContent = "正在上传…";
  renderPaperList();
  const failed = [];
  let uploaded = 0;
  let duplicates = 0;
  try {
    for (const file of files) {
      const body = new FormData();
      body.append("file", file);
      body.append("topic_id", topicId);
      body.append("auto_parse", "true");
      try {
        const res = await apiFetch("/api/papers/upload", { method: "POST", body });
        if (res.duplicate_in_folder) duplicates++;
        else uploaded++;
      } catch (err) {
        failed.push(`${file.name}：${err.message}`);
      }
    }
    showToast([`已上传 ${uploaded} 篇`, duplicates ? `跳过 ${duplicates} 篇重复论文` : "", ...failed].filter(Boolean).join("；"));
    await performAction(() => loadTopics(), "无法刷新文献库");
  } finally {
    state.uploading = false;
    el("pdfUploadBtn").disabled = false;
    el("pdfUploadBtn").textContent = "上传 PDF";
    if (state.folder.paperCount !== null) renderPaperList();
  }
}

async function triggerPaperParse(paperId) {
  await apiFetch(`/api/papers/${paperId}/parse`, { method: "POST" });
  showToast("已提交重新解析");
  await loadPapers();
}

async function deletePaperForever(paperId) {
  if (!confirm("确定删除这篇论文及其原始 PDF 和解析数据？此操作不可恢复。")) return;
  await apiFetch(`/api/papers/${paperId}`, { method: "DELETE" });
  if (state.inspectorId === paperId) closeInspector();
  state.selectedPaperIds.delete(paperId);
  closeReaderTab(paperId, false);
  showToast("论文已删除");
  await loadTopics();
}

// ==================== 单篇阅读工作区（PDF.js 文本层 + 矩形框选 + 浮动操作栏） ====================

function ensurePdfJs() {
  if (!state.pdfjsPromise) {
    state.pdfjsPromise = import("/static/vendor/pdfjs/pdf.min.mjs?v=4.10.38").then((mod) => {
      mod.GlobalWorkerOptions.workerSrc = "/static/vendor/pdfjs/pdf.worker.min.mjs?v=4.10.38";
      return mod;
    });
  }
  return state.pdfjsPromise;
}

function getReaderPdfDocument(reader) {
  const url = `/api/papers/${reader.paper.id}/pdf?t=${encodeURIComponent(reader.paper.updated_at || "")}`;
  if (!reader.pdfDocPromise || reader.pdfDocUrl !== url) {
    reader.pdfDocUrl = url;
    reader.pdfDocPromise = ensurePdfJs().then((pdfjsLib) => pdfjsLib.getDocument({ url }).promise);
  }
  return reader.pdfDocPromise;
}

function setCurrent(button, active, attribute) {
  if (!button) return;
  button.classList.toggle("active", active);
  if (attribute === "aria-current" && !active) button.removeAttribute(attribute);
  else button.setAttribute(attribute, String(active));
}

function renderDocTabs() {
  el("topDocTabs").innerHTML = `
    <div class="doc-tab ${state.reader ? "" : "active"}"><button id="libraryTab" class="doc-tab-title" ${state.reader ? "" : 'aria-current="true"'} onclick="activateLibraryTab()">文献库</button></div>
    ${Array.from(state.readers.values(), ({ paper }) => `
      <div class="doc-tab ${state.reader?.paper.id === paper.id ? "active" : ""}">
        <button id="readerTab${paper.id}" class="doc-tab-title" title="${escapeHtml(paper.title)}"
          ${state.reader?.paper.id === paper.id ? 'aria-current="true"' : ""} onclick="openPaperDetail(${paper.id})">${escapeHtml(paper.title)}</button>
        <button class="doc-tab-close" aria-label="关闭 ${escapeHtml(paper.title)}" onclick="closeReaderTab(${paper.id})">关闭</button>
      </div>`).join("")}`;
}

function hidePdfFloatingSelectionUI(clearBrowserSelection = false) {
  state.activePdfSelection = null;
  const menu = el("pdfFloatingMenu");
  const dragBox = el("pdfDragBox");
  if (menu) {
    menu.hidden = true;
    menu.dataset.highlightId = "";
  }
  if (dragBox) dragBox.hidden = true;
  if (clearBrowserSelection && window.getSelection) {
    window.getSelection().removeAllRanges();
  }
}

function activateLibraryTab(focus = true) {
  state.readerRequest++;
  saveReaderDrafts();
  hidePdfFloatingSelectionUI(true);
  state.reader = null;
  el("libraryShell").hidden = false;
  el("readerShell").classList.remove("active");
  el("pdfNativeFrame").removeAttribute("src");
  renderDocTabs();
  if (state.libraryView === "notes") loadGlobalNotes();
  else if (state.libraryView === "history") loadQaHistory();
  if (focus) el("libraryTab").focus();
}

function closeReaderTab(paperId, focus = true) {
  state.readerRequest++;
  state.readers.delete(paperId);
  if (state.reader?.paper.id === paperId) activateLibraryTab(focus);
  else {
    renderDocTabs();
    if (focus) el(state.reader ? `readerTab${state.reader.paper.id}` : "libraryTab").focus();
  }
}

function saveReaderDrafts() {
  if (!state.reader) return;
  state.reader.translationText = el("selectionTranslateInput").value;
  state.reader.question = el("singlePaperQaInput").value;
}

async function openPaperDetail(paperId, targetPage, quote = "") {
  const request = ++state.readerRequest;
  try {
    let reader = state.readers.get(paperId);
    if (!reader) {
      const paper = await apiFetch(`/api/papers/${paperId}`);
      if (request !== state.readerRequest) return;
      reader = {
        paper,
        page: 1,
        subTab: "summary",
        mode: "text",
        zoom: null,
        quote: "",
        results: {},
        translationText: "",
        translationPage: null,
        translationCrop: null,
        question: "",
        questionPage: null,
      };
      state.readers.set(paperId, reader);
    }
    const changedReader = state.reader !== reader;
    saveReaderDrafts();
    if (targetPage != null) {
      reader.page = Math.min(Math.max(1, targetPage), Math.max(1, reader.paper.page_count));
      if (reader.mode === "native") reader.mode = "text";
      reader.quote = quote;
    }
    state.reader = reader;
    state.editingReaderNote = null;
    el("libraryShell").hidden = true;
    el("readerShell").classList.add("active");
    el("selectionTranslateInput").value = reader.translationText;
    renderTranslationCropPreview();
    updateTranslationSourceHint();
    el("singlePaperQaInput").value = reader.question;
    syncResult("translation");
    syncResult("singleQa");
    renderDocTabs();
    renderReaderHeading();
    switchReaderSubTab(reader.subTab);
    renderMainFigureAndStructuredOverview();
    loadReaderNotes();
    if (changedReader) document.querySelectorAll(".study-body").forEach((panel) => { panel.scrollTop = 0; });
    await renderReaderPage(true);
    el(targetPage != null ? "readerPageInput" : `readerTab${paperId}`)?.focus();
  } catch (err) {
    if (request === state.readerRequest) showToast(`无法打开论文：${err.message}`);
  }
}

async function refreshReader(reader) {
  const id = reader.paper.id;
  const previous = reader.paper;
  const paper = await apiFetch(`/api/papers/${id}`);
  if (state.readers.get(id) !== reader || reader.paper !== previous) return;
  reader.paper = paper;
  reader.page = Math.min(reader.page, Math.max(1, paper.page_count));
  if (reader === state.reader) {
    renderReaderHeading();
    renderMainFigureAndStructuredOverview();
    loadReaderNotes();
    await renderReaderPage();
  }
}

function renderReaderHeading() {
  const paper = state.reader.paper;
  el("readerTitle").textContent = paper.title;
  el("readerFolderName").textContent = folderPath(paper.folder_id);
}

function switchReaderSubTab(tab) {
  state.reader.subTab = tab;
  document.querySelectorAll("[data-rsub]").forEach((button) => setCurrent(button, button.dataset.rsub === tab, "aria-pressed"));
  document.querySelectorAll(".study-body").forEach((panel) => { panel.hidden = panel.id !== `rsub-${tab}`; });
  if (tab === "notes") loadReaderNotes();
}

function setPdfViewMode(mode) {
  const normalized = mode === "rect" ? "rect" : "text";
  state.reader.mode = normalized;
  hidePdfFloatingSelectionUI(true);
  renderReaderPage(false);
}

function adjustReaderZoom(delta) {
  if (!state.reader) return;
  const current = state.reader.effectiveScale || 1.15;
  state.reader.zoom = Math.min(2.6, Math.max(0.65, Math.round((current + delta) * 100) / 100));
  renderReaderPage(false);
}

function resetReaderZoom() {
  if (!state.reader) return;
  state.reader.zoom = null;
  renderReaderPage(false);
}

const HIGHLIGHT_COLOR_MAP = {
  amber: "yellow",
  yellow: "yellow",
  red: "red",
  green: "green",
  blue: "blue",
  orange: "orange",
};

function renderPageHighlights() {
  const layer = el("pdfHighlightLayer");
  if (!layer || !state.reader) return;
  const { paper, page } = state.reader;
  const highlights = (paper.highlights || []).filter((h) => h.page_num === page);
  layer.innerHTML = highlights
    .map((h) => {
      const colorClass = `hl-color-${HIGHLIGHT_COLOR_MAP[h.color] || "yellow"}`;
      return (h.rects || [])
        .map(
          (r) =>
            `<div class="pdf-hl-mark ${colorClass} ${h.selection_mode === "rect" ? "rect-mark" : ""}"
                  style="left:${(r[0] * 100).toFixed(3)}%;top:${(r[1] * 100).toFixed(3)}%;width:${(r[2] * 100).toFixed(3)}%;height:${(r[3] * 100).toFixed(3)}%;"
                  title="点击可移除高亮"
                  onclick="event.stopPropagation(); onSavedHighlightClick(event, ${h.id})"></div>`
        )
        .join("");
    })
    .join("");
}

async function onSavedHighlightClick(event, highlightId) {
  if (!state.reader) return;
  const hl = (state.reader.paper.highlights || []).find((item) => item.id === highlightId);
  if (!hl) return;
  if (confirm("移除这处页面高亮吗？")) {
    await performAction(async () => {
      await apiFetch(`/api/highlights/${highlightId}`, { method: "DELETE" });
      state.reader.paper.highlights = (state.reader.paper.highlights || []).filter((item) => item.id !== highlightId);
      renderPageHighlights();
      showToast("已移除页面高亮");
    }, "移除高亮失败");
  }
}

async function renderReaderPage(scrollToTop = false) {
  if (!state.reader) return;
  const reader = state.reader;
  const { paper, page, quote } = reader;
  const mode = reader.mode === "rect" ? "rect" : "text";
  reader.mode = mode;
  const pdfUrl = `/api/papers/${paper.id}/pdf`;
  const pageObj = (paper.pages || []).find((entry) => entry.page_num === page);
  const viewportEl = el("pdfPageViewport");
  const stageWrapper = el("pdfStageWrapper");
  const canvas = el("pdfCanvas");
  const fallbackImg = el("readerPageImg");
  const textLayerDiv = el("pdfTextLayer");
  const rectLayerDiv = el("pdfRectLayer");
  const notice = el("readerPageNotice");

  hidePdfFloatingSelectionUI(false);
  setCurrent(el("pdfModeTextBtn"), mode === "text", "aria-pressed");
  setCurrent(el("pdfModeRectBtn"), mode === "rect", "aria-pressed");
  el("readerModeHint").hidden = mode !== "rect";
  el("pdfZoomControls").hidden = false;
  el("readerPageInput").value = page;
  el("readerPageInput").max = Math.max(1, paper.page_count);
  el("readerTotalPages").textContent = paper.page_count;
  el("readerPrevPage").disabled = page <= 1;
  el("readerNextPage").disabled = page >= paper.page_count;
  el("readerDownloadPdfLink").href = `${pdfUrl}#page=${page}`;
  el("readerQuoteBar").hidden = !quote;
  el("readerQuoteBar").innerHTML = quote
    ? `<div style="display:flex;justify-content:space-between;align-items:flex-start;gap:10px;">
         <span><strong>第 ${page} 页原文定位：</strong>${escapeHtml(quote)}</span>
         <button class="text-link-btn" onclick="clearReaderQuoteSpotlight()">清除定位</button>
       </div>`
    : "";

  viewportEl.hidden = false;
  renderPageLayoutPane(pageObj);

  if (scrollToTop) viewportEl.scrollTop = 0;

  rectLayerDiv.hidden = mode !== "rect";
  textLayerDiv.style.pointerEvents = mode === "text" ? "auto" : "none";

  const renderSeq = (reader.renderSeq = (reader.renderSeq || 0) + 1);
  if (reader.activeRenderTask) {
    try { reader.activeRenderTask.cancel(); } catch (_) {}
    reader.activeRenderTask = null;
  }
  if (reader.activeTextLayer) {
    try { reader.activeTextLayer.cancel(); } catch (_) {}
    reader.activeTextLayer = null;
  }

  try {
    const [pdfjsLib, pdfDoc] = await Promise.all([ensurePdfJs(), getReaderPdfDocument(reader)]);
    if (state.reader !== reader || reader.renderSeq !== renderSeq) return;

    const pdfPage = await pdfDoc.getPage(page);
    if (state.reader !== reader || reader.renderSeq !== renderSeq) return;

    const baseViewport = pdfPage.getViewport({ scale: 1 });
    const availWidth = Math.max(300, (viewportEl.clientWidth || 680) - 34);
    const fitScale = Math.min(1.85, Math.max(0.72, availWidth / baseViewport.width));
    const scale = reader.zoom || fitScale;
    reader.effectiveScale = scale;
    el("readerZoomResetBtn").textContent = reader.zoom ? `${Math.round(scale * 100)}%` : "适应宽度";

    const viewport = pdfPage.getViewport({ scale });
    // 至少 2x 超采样渲染，避免 100%/125% 缩放屏下双栏小字发虚与亚像素模糊
    const outputScale = Math.min(3, Math.max(window.devicePixelRatio || 1, 2));
    const cssWidth = Math.round(viewport.width);
    const cssHeight = Math.round(viewport.height);

    stageWrapper.hidden = false;
    notice.hidden = true;
    fallbackImg.hidden = true;
    canvas.hidden = false;

    stageWrapper.style.width = `${cssWidth}px`;
    stageWrapper.style.height = `${cssHeight}px`;
    stageWrapper.style.setProperty("--scale-factor", String(scale));
    stageWrapper.style.setProperty("--total-scale-factor", String(scale));

    canvas.width = Math.round(cssWidth * outputScale);
    canvas.height = Math.round(cssHeight * outputScale);
    canvas.style.width = `${cssWidth}px`;
    canvas.style.height = `${cssHeight}px`;

    const ctx = canvas.getContext("2d", { alpha: false });
    const renderTask = pdfPage.render({
      canvasContext: ctx,
      viewport,
      transform: [outputScale, 0, 0, outputScale, 0, 0],
    });
    reader.activeRenderTask = renderTask;
    await renderTask.promise;
    if (state.reader !== reader || reader.renderSeq !== renderSeq) return;

    textLayerDiv.innerHTML = "";
    pdfjsLib.setLayerDimensions(textLayerDiv, viewport);
    const textLayer = new pdfjsLib.TextLayer({
      textContentSource: pdfPage.streamTextContent(),
      container: textLayerDiv,
      viewport,
    });
    reader.activeTextLayer = textLayer;
    await textLayer.render();
    if (state.reader !== reader || reader.renderSeq !== renderSeq) return;

    renderPageHighlights();
  } catch (err) {
    if (err?.name === "RenderingCancelledException") return;
    if (state.reader !== reader || reader.renderSeq !== renderSeq) return;

    // 降级到服务端预渲染 PNG，保证任何环境下均可阅读与框选
    canvas.hidden = true;
    textLayerDiv.innerHTML = "";
    if (pageObj) {
      stageWrapper.hidden = false;
      stageWrapper.style.width = "auto";
      stageWrapper.style.height = "auto";
      fallbackImg.hidden = false;
      fallbackImg.src = `${pageObj.image_url}?t=${encodeURIComponent(paper.updated_at)}`;
      fallbackImg.alt = `论文第 ${page} 页`;
      notice.hidden = true;
      renderPageHighlights();
    } else {
      stageWrapper.hidden = true;
      notice.hidden = false;
      notice.textContent = `第 ${page} 页加载失败，可点击右上角「新窗口打开」查看原文件。`;
    }
  }
}

function clearReaderQuoteSpotlight() {
  if (!state.reader) return;
  state.reader.quote = "";
  el("readerQuoteBar").hidden = true;
}

function showPdfFloatingMenuAt(anchorBox, isRectMode) {
  const menu = el("pdfFloatingMenu");
  const stage = el("pdfStageWrapper");
  if (!menu || !stage) return;

  el("floatingSetMainFigBtn").hidden = !isRectMode;
  menu.hidden = false;

  const stageW = stage.clientWidth || 600;
  const stageH = stage.clientHeight || 800;
  const menuW = menu.offsetWidth || 240;
  const menuH = menu.offsetHeight || 40;

  let left = (anchorBox.left + anchorBox.right) / 2 - menuW / 2;
  left = Math.max(8, Math.min(stageW - menuW - 8, left));

  let top = anchorBox.bottom + 8;
  if (top + menuH > stageH - 8 && anchorBox.top - menuH - 8 >= 6) {
    top = anchorBox.top - menuH - 8;
  }
  menu.style.left = `${Math.round(left)}px`;
  menu.style.top = `${Math.round(Math.max(6, top))}px`;
}

function checkPdfTextLayerSelection() {
  if (!state.reader || state.reader.mode !== "text") return;
  const sel = window.getSelection();
  const textLayer = el("pdfTextLayer");
  const stage = el("pdfStageWrapper");
  if (!sel || sel.isCollapsed || !sel.rangeCount || !textLayer || !stage) {
    return;
  }
  const range = sel.getRangeAt(0);
  if (!textLayer.contains(range.commonAncestorContainer)) return;

  const text = sel.toString().trim();
  if (!text) return;

  const stageRect = stage.getBoundingClientRect();
  if (stageRect.width <= 0 || stageRect.height <= 0) return;

  const clientRects = Array.from(range.getClientRects()).filter((r) => r.width > 1 && r.height > 1);
  if (!clientRects.length) return;

  const normRects = clientRects.map((r) => [
    Math.max(0, Math.min(1, (r.left - stageRect.left) / stageRect.width)),
    Math.max(0, Math.min(1, (r.top - stageRect.top) / stageRect.height)),
    Math.max(0.002, Math.min(1, r.width / stageRect.width)),
    Math.max(0.002, Math.min(1, r.height / stageRect.height)),
  ]);

  const bounds = {
    left: Math.min(...clientRects.map((r) => r.left - stageRect.left)),
    top: Math.min(...clientRects.map((r) => r.top - stageRect.top)),
    right: Math.max(...clientRects.map((r) => r.right - stageRect.left)),
    bottom: Math.max(...clientRects.map((r) => r.bottom - stageRect.top)),
  };
  const bbox1000 = [
    Math.round((bounds.top / stageRect.height) * 1000),
    Math.round((bounds.left / stageRect.width) * 1000),
    Math.round((bounds.bottom / stageRect.height) * 1000),
    Math.round((bounds.right / stageRect.width) * 1000),
  ];

  state.activePdfSelection = {
    mode: "text",
    paperId: state.reader.paper.id,
    pageNum: state.reader.page,
    text,
    rects: normRects,
    bbox1000,
  };
  showPdfFloatingMenuAt(bounds, false);
}

function initPdfSelectionInteractions() {
  const viewportEl = el("pdfPageViewport");
  const rectLayer = el("pdfRectLayer");
  const dragBox = el("pdfDragBox");
  const stage = el("pdfStageWrapper");

  viewportEl.addEventListener("mouseup", (e) => {
    if (e.target.closest("#pdfFloatingMenu")) return;
    if (state.reader?.mode === "text") {
      setTimeout(checkPdfTextLayerSelection, 10);
    }
  });

  document.addEventListener("mousedown", (e) => {
    if (!e.target.closest("#pdfFloatingMenu") && !e.target.closest("#pdfRectLayer")) {
      if (state.activePdfSelection?.mode === "text") {
        el("pdfFloatingMenu").hidden = true;
        state.activePdfSelection = null;
      }
    }
  });

  let dragStart = null;
  rectLayer.addEventListener("pointerdown", (e) => {
    if (!state.reader || state.reader.mode !== "rect" || e.button !== 0) return;
    const stageRect = stage.getBoundingClientRect();
    dragStart = {
      x: Math.max(0, Math.min(stageRect.width, e.clientX - stageRect.left)),
      y: Math.max(0, Math.min(stageRect.height, e.clientY - stageRect.top)),
    };
    el("pdfFloatingMenu").hidden = true;
    state.activePdfSelection = null;
    dragBox.hidden = false;
    dragBox.style.left = `${dragStart.x}px`;
    dragBox.style.top = `${dragStart.y}px`;
    dragBox.style.width = "0px";
    dragBox.style.height = "0px";
    rectLayer.setPointerCapture(e.pointerId);
  });

  rectLayer.addEventListener("pointermove", (e) => {
    if (!dragStart) return;
    const stageRect = stage.getBoundingClientRect();
    const curX = Math.max(0, Math.min(stageRect.width, e.clientX - stageRect.left));
    const curY = Math.max(0, Math.min(stageRect.height, e.clientY - stageRect.top));
    const left = Math.min(dragStart.x, curX);
    const top = Math.min(dragStart.y, curY);
    const width = Math.abs(curX - dragStart.x);
    const height = Math.abs(curY - dragStart.y);
    dragBox.style.left = `${left}px`;
    dragBox.style.top = `${top}px`;
    dragBox.style.width = `${width}px`;
    dragBox.style.height = `${height}px`;
  });

  rectLayer.addEventListener("pointerup", (e) => {
    if (!dragStart) return;
    const stageRect = stage.getBoundingClientRect();
    const curX = Math.max(0, Math.min(stageRect.width, e.clientX - stageRect.left));
    const curY = Math.max(0, Math.min(stageRect.height, e.clientY - stageRect.top));
    const left = Math.min(dragStart.x, curX);
    const top = Math.min(dragStart.y, curY);
    const width = Math.abs(curX - dragStart.x);
    const height = Math.abs(curY - dragStart.y);
    dragStart = null;

    if (width < 12 || height < 12 || stageRect.width <= 0 || stageRect.height <= 0) {
      dragBox.hidden = true;
      return;
    }

    const rect01 = [
      left / stageRect.width,
      top / stageRect.height,
      width / stageRect.width,
      height / stageRect.height,
    ];
    const bbox1000 = [
      Math.round(rect01[1] * 1000 * 10) / 10,
      Math.round(rect01[0] * 1000 * 10) / 10,
      Math.round((rect01[1] + rect01[3]) * 1000 * 10) / 10,
      Math.round((rect01[0] + rect01[2]) * 1000 * 10) / 10,
    ];

    state.activePdfSelection = {
      mode: "rect",
      paperId: state.reader.paper.id,
      pageNum: state.reader.page,
      text: "",
      rects: [rect01],
      bbox1000,
    };
    showPdfFloatingMenuAt(
      { left, top, right: left + width, bottom: top + height },
      true
    );
  });
}

async function handlePdfSelectionAction(action, highlightColor = "yellow") {
  const sel = state.activePdfSelection;
  if (!sel || !state.reader) return;
  const reader = state.reader;
  hidePdfFloatingSelectionUI(action !== "translate");

  if (action === "highlight") {
    const color = HIGHLIGHT_COLOR_MAP[highlightColor] || "yellow";
    await performAction(async () => {
      const created = await postJson(`/api/papers/${sel.paperId}/highlights`, {
        page_num: sel.pageNum,
        selection_mode: sel.mode,
        selected_text: sel.text,
        rects: sel.rects,
        color,
      });
      reader.paper.highlights = [...(reader.paper.highlights || []), created];
      renderPageHighlights();
      if (window.getSelection) window.getSelection().removeAllRanges();
      showToast("已在当前页面添加高亮（点击高亮可移除）");
    }, "添加高亮失败");
    return;
  }

  if (action === "main-figure" && sel.mode === "rect") {
    await performAction(async () => {
      showToast("正在裁剪框选区域并更新核心主图…");
      const resp = await postJson(`/api/papers/${sel.paperId}/main-figure`, {
        page_num: sel.pageNum,
        bbox_1000: sel.bbox1000,
        label: `Figure (第 ${sel.pageNum} 页框选主图)`,
      });
      reader.paper = resp.paper;
      renderMainFigureAndStructuredOverview();
      switchReaderSubTab("summary");
      await loadPapers();
      showToast("已将框选区域保存为论文核心主图");
    }, "更新主图失败");
    return;
  }

  if (action === "translate") {
    switchReaderSubTab("translate");
    if (sel.mode === "text") {
      reader.translationCrop = null;
      reader.translationPage = sel.pageNum;
      el("selectionTranslateInput").value = sel.text;
      renderTranslationCropPreview();
      updateTranslationSourceHint();
      if (window.getSelection) window.getSelection().removeAllRanges();
      await runSelectionTranslation();
    } else {
      await runRegionTranslation(sel);
    }
    return;
  }

  if (action === "explain") {
    switchReaderSubTab("paper-qa");
    if (sel.mode === "text") {
      if (window.getSelection) window.getSelection().removeAllRanges();
      const snippet = sel.text.replace(/\s+/g, " ");
      reader.questionPage = sel.pageNum;
      el("singlePaperQaInput").value = `请结合第 ${sel.pageNum} 页上下文，深入讲解这段内容及其中涉及的方法或公式：「${snippet}」`;
      await runSinglePaperQA();
    } else {
      await runRegionExplain(sel);
    }
    return;
  }

  if (action === "note") {
    if (window.getSelection) window.getSelection().removeAllRanges();
    switchReaderSubTab("notes");
    await performAction(async () => {
      let cropUrl = "";
      let selectedText = sel.text;
      if (sel.mode === "rect") {
        showToast("正在裁剪框选区域并保存至个人笔记…");
        const crop = await postJson(`/api/papers/${sel.paperId}/crop`, {
          page_num: sel.pageNum,
          bbox_1000: sel.bbox1000,
        });
        cropUrl = crop.image_url;
        selectedText = crop.extracted_text || "";
      }
      const saved = await postJson("/api/notes", {
        source_type: "selection",
        selection_mode: sel.mode,
        topic_id: reader.paper.folder_id,
        paper_id: reader.paper.id,
        page_num: sel.pageNum,
        selected_text: selectedText,
        crop_image_url: cropUrl,
        bbox_1000: sel.bbox1000,
      });
      refreshTotalNotesBadge();
      loadTopics();
      await loadReaderNotes(saved.id);
      showToast("选区已一键保存为个人笔记，可在下方补充个人批注");
    }, "保存选区笔记失败");
  }
}

function goToReaderPage(page) {
  const reader = state.reader;
  if (!Number.isInteger(page)) {
    showToast("请输入整数页码");
    el("readerPageInput").value = reader.page;
    return;
  }
  const next = Math.min(Math.max(1, page), Math.max(1, reader.paper.page_count));
  if (next !== reader.page) reader.quote = "";
  reader.page = next;
  renderReaderPage(true);
}

function changeReaderPage(delta) {
  goToReaderPage(state.reader.page + delta);
}

function jumpReaderPageInput() {
  goToReaderPage(el("readerPageInput").valueAsNumber);
}

function jumpToEvidence(paperId, pageNum, quote = "") {
  openPaperDetail(paperId, pageNum, quote);
}

function renderMainFigureAndStructuredOverview() {
  const container = el("rsub-summary");
  const { paper: p, savingFigure } = state.reader;

  const mf = p.main_figure || {};
  const cacheBust = `?t=${encodeURIComponent(p.updated_at)}`;
  let mfHeroHtml = "";

  if (mf.has_main_figure) {
    const analysis = mf.analysis || {};
    const modules = Array.isArray(analysis.core_modules) ? analysis.core_modules : [];
    const modulesHtml = modules.length
      ? `<div style="margin-top:8px;">
          <strong>核心模块</strong>
          ${modules
            .map(
              (m) =>
                `<div><strong>${escapeHtml(m.name || "")}</strong>：${escapeHtml(m.role || "")}</div>`
            )
            .join("")}
        </div>`
      : "";

    const safeImgUrl = `${mf.image_url}${cacheBust}`;
    mfHeroHtml = `
      <div class="section-box">
        <h2>核心主图</h2>
        <div class="action-group">
          <button class="btn btn-sm" onclick="jumpToEvidence(${p.id}, ${mf.page_num || 1}, ${jsArg(mf.caption || "")})">定位第 ${mf.page_num} 页</button>
          <a class="btn btn-sm" href="${escapeHtml(mf.download_url)}" download>下载主图</a>
        </div>

        <div class="field-grid">
          <div class="main-figure-img-box">
            <button class="figure-preview" aria-label="查看主图大图" onclick="openImageLightbox(${jsArg(safeImgUrl)}, ${jsArg(p.title + " - 核心主图")})">
              <img class="main-figure-img" src="${escapeHtml(safeImgUrl)}" alt="论文核心主图" />
            </button>
          </div>

          <div class="field-grid">
            ${mf.caption ? `<div class="semantic-quote" style="margin-top:0;"><strong>原始图注：</strong>${escapeHtml(mf.caption)}</div>` : ""}
            ${analysis.overview ? `<div class="semantic-item">
              <div class="semantic-label">1. 框架核心总览 (Overview)</div>
              <div style="font-size:12.5px;margin-top:4px;line-height:1.55;">${escapeHtml(analysis.overview || "")}</div>
            </div>` : ""}
            ${
              analysis.data_flow
                ? `<div class="semantic-item">
                    <div class="semantic-label">2. 输入-处理-输出数据流 (Data Flow)</div>
                    <div style="font-size:12.5px;margin-top:4px;line-height:1.55;">${escapeHtml(analysis.data_flow)}</div>
                    ${modulesHtml}
                  </div>`
                : ""
            }
            ${
              analysis.reading_guide
                ? `<div class="semantic-item">
                    <div class="semantic-label">3. 读图顺序指南</div>
                    <div style="font-size:12.5px;margin-top:4px;color:#475569;">${escapeHtml(analysis.reading_guide)}</div>
                  </div>`
                : ""
            }
          </div>
          ${figureForm(mf.page_num)}
        </div>
      </div>
    `;
  } else {
    mfHeroHtml = `
      <div class="section-box">
        <h2>核心主图</h2>
        <p class="field-hint">尚无主图。可指定页码，由系统尝试裁剪该页的主要图形。</p>
        ${figureForm(state.reader.page)}
      </div>
    `;
  }

  if (!p.structured) {
    const message = isParsing(p) ? "解析完成后可查看摘要与结构化字段。" : "这篇论文暂无可用的结构化摘要。";
    container.innerHTML = `<div class="section-box"><h2>论文摘要</h2>${parseStatus(p)}<p>${message}</p>
      ${p.abstract ? `<div class="prose-text">${escapeHtml(p.abstract)}</div>` : ""}</div>${mfHeroHtml}`;
    return;
  }

  const s = p.structured;
  const evs = s.field_evidences || {};
  const summarySectionHtml = s.summary_markdown
    ? `
      <div class="panel-card" style="margin-bottom:16px;">
        <div class="panel-card-header">
          <h2>论文摘要</h2>
          <button class="btn btn-sm" onclick="presetSingleQA('请详细讲解这篇论文的核心方法、创新点与关键公式。')">就本篇提问</button>
        </div>
        <div class="panel-card-body">
          <div class="markdown-body">${renderMarkdown(s.summary_markdown)}</div>
        </div>
      </div>
    `
    : "";

  let structHtml = `
    ${summarySectionHtml}${mfHeroHtml}
    <div class="panel-card">
      <div class="panel-card-header">
        <h2>结构化笔记</h2>
      </div>
      <div class="panel-card-body">
        <div class="field-grid">
  `;

  for (const [fKey, fLabel] of Object.entries(FIELD_LABELS)) {
    const val = s[fKey] || "未提取";
    const isMissing = val === "未提取" || val === "未报告";
    const ev = evs[fKey] || {};
    const elemRef = ev.element_ref || ev.figure_or_table || "";
    const pageBtn = ev.page
      ? `<button class="cite-jump-btn" onclick="jumpToEvidence(${p.id}, ${ev.page}, ${jsArg(ev.quote || "")})">定位第 ${ev.page} 页 ${elemRef ? "· " + escapeHtml(elemRef) : ""}</button>`
      : "";

    structHtml += `
      <div class="semantic-item">
        <div class="semantic-item-head">
          <span class="semantic-label">${escapeHtml(fLabel)}</span>
          ${pageBtn}
        </div>
        <div class="semantic-value ${isMissing ? "missing" : ""}">${escapeHtml(val)}</div>
        ${ev.quote ? `<div class="semantic-quote">原文证据链摘录：${escapeHtml(ev.quote)}</div>` : ""}
      </div>
    `;
  }

  structHtml += `</div></div></div>`;
  container.innerHTML = structHtml;

  function figureForm(page) {
    return `<div class="action-group figure-form">
      <label for="manualMfPageInput">主图页码</label>
      <input id="manualMfPageInput" type="number" min="1" max="${p.page_count}" value="${page}" />
      <button class="btn btn-sm" ${savingFigure || !p.page_count || isParsing(p) ? "disabled" : ""} onclick="manualReselectMainFigure(this)">${savingFigure ? "正在保存…" : "从该页保存主图"}</button>
    </div>`;
  }
}

async function manualReselectMainFigure(button) {
  const reader = state.reader;
  const page = el("manualMfPageInput").valueAsNumber;
  if (!Number.isInteger(page) || page < 1 || page > reader.paper.page_count) {
    showToast(`请输入 1 到 ${reader.paper.page_count} 之间的整数页码`);
    return;
  }
  await performAction(async () => {
    reader.savingFigure = true;
    button.textContent = "正在保存…";
    try {
      const resp = await postJson(`/api/papers/${reader.paper.id}/main-figure`, {
        page_num: page, label: `Figure (第 ${page} 页主图)`,
      });
      reader.paper = resp.paper;
      showToast("主图已保存");
      await loadPapers();
    } finally {
      reader.savingFigure = false;
      if (state.reader === reader) renderMainFigureAndStructuredOverview();
    }
  }, "保存主图失败", button);
}

function renderPageLayoutPane(pageObj) {
  const pane = el("readerPageTextPane");
  const page = state.reader.page;
  if (pane.renderedPage === pageObj && pane.pageNumber === page) return;
  pane.renderedPage = pageObj;
  pane.pageNumber = page;
  if (!pageObj) {
    pane.innerHTML = resultNote(`第 ${page} 页暂无提取文本，仍可粘贴原文翻译。`);
    return;
  }

  const ftHtml = (pageObj.figures_tables || []).length
    ? pageObj.figures_tables
        .map(
          (ft) => `
        <div class="semantic-item">
          <div class="semantic-label">${escapeHtml(ft.label || ft.kind)} (${escapeHtml(ft.position || "")})</div>
          <div style="font-size:12px;color:#475569;margin-top:3px;">图注/表题：${escapeHtml(ft.caption || "")}</div>
          <div style="font-size:12.5px;margin-top:4px;">解读：${escapeHtml(ft.summary || "")}</div>
          ${ft.extraction_status === "needs_review"
            ? `<div style="font-size:12px;color:#92400e;margin-top:4px;">表格文字为坐标提取结果，行列与符号须核对原页。</div>
               <pre style="font-size:12px;white-space:pre-wrap;">${escapeHtml((ft.text_lines || []).join("\n"))}</pre>`
            : ft.extraction_status === "caption_only"
              ? `<div style="font-size:12px;color:#92400e;margin-top:4px;">仅识别到表题，表格内容请查看原页。</div>`
              : ""}
        </div>`
        )
        .join("")
    : `<div style="font-size:12.5px;color:#64748b;">本页未检测到独立图表。</div>`;

  const formulaHtml = (pageObj.formulas || []).length
    ? pageObj.formulas
        .map(
          (fm) => `
        <div class="semantic-item">
          <code style="font-size:12.5px;display:block;margin-bottom:4px;">${escapeHtml(fm.latex || fm.raw_text || "")}</code>
          <div style="font-size:12px;color:#475569;">${escapeHtml(fm.meaning || "")}</div>
        </div>`
        )
        .join("")
    : `<div style="font-size:12.5px;color:#64748b;">本页未提取到显著独立公式。</div>`;

  pane.innerHTML = `
    <section class="section-box">
      <div class="section-box-header">
        <h2>第 ${page} 页原文</h2>
        <button id="usePageSelection" class="btn btn-sm" disabled onmousedown="event.preventDefault()" onclick="captureTextSelection()">使用选中文本</button>
      </div>
      <div id="readerSourceText" class="markdown-body">${renderMarkdown(pageObj.vlm_markdown || "本页未提取到正文。")}</div>
    </section>
    <details class="section-box"><summary>查看本页图表</summary><div class="field-grid">${ftHtml}</div></details>
    <details class="section-box"><summary>查看本页公式</summary><div class="field-grid">${formulaHtml}</div></details>
  `;
}

function readerSourceSelection() {
  const source = el("readerSourceText");
  const selection = window.getSelection();
  if (!selection?.rangeCount || !source?.contains(selection.getRangeAt(0).commonAncestorContainer)) return "";
  return selection.toString().trim();
}

function captureTextSelection() {
  const text = readerSourceSelection();
  if (!text) {
    showToast("请先在本页原文中选中需要翻译的文字");
    return;
  }
  state.reader.translationCrop = null;
  state.reader.translationPage = state.reader.page;
  el("selectionTranslateInput").value = text;
  renderTranslationCropPreview();
  updateTranslationSourceHint();
  el("selectionTranslateInput").focus();
}

function renderTranslationCropPreview() {
  const box = el("translationCropPreview");
  const crop = state.reader?.translationCrop;
  if (!box) return;
  if (!crop) {
    box.hidden = true;
    box.innerHTML = "";
    return;
  }
  box.hidden = false;
  box.innerHTML = `
    <div style="display:flex;justify-content:space-between;align-items:center;">
      <span class="kv-label">第 ${crop.page_num} 页框选区域预览</span>
      <button class="text-link-btn" onclick="clearTranslationCrop()">清除框选</button>
    </div>
    <img src="${escapeHtml(crop.image_url)}" alt="框选区域预览" onclick="openImageLightbox(${jsArg(crop.image_url)}, '框选区域预览')" />
  `;
}

function clearTranslationCrop() {
  if (!state.reader) return;
  state.reader.translationCrop = null;
  renderTranslationCropPreview();
}

function updateTranslationSourceHint() {
  const page = state.reader?.translationPage ?? null;
  el("translationSourceHint").hidden = page === null;
  el("translationSourceHint").textContent = page === null ? "" : `选自本篇第 ${page} 页`;
}

function formatTranslationHtml(res) {
  const termsHtml = (res.key_terms || []).length
    ? `<div style="margin-top:6px;padding-top:6px;border-top:1px dashed #cbd5e1;font-size:12px;">
        <strong>专业术语释义：</strong>
        ${res.key_terms.map((t) => `<span style="margin-right:10px;"><code>${escapeHtml(t.term)}</code>：${escapeHtml(t.explanation)}</span>`).join("")}
      </div>`
    : "";
  return `
    <div class="translation-result">
      <h2>译文</h2>
      <div class="prose-text">${escapeHtml(res.translation)}</div>
      ${termsHtml}
      ${res.sentence_notes ? `<p class="field-hint">${escapeHtml(res.sentence_notes)}</p>` : ""}
    </div>
  `;
}

async function runRegionTranslation(sel) {
  const reader = state.reader;
  if (!reader || reader.results.translation?.pending) return;
  const result = { pending: true, html: resultNote("正在裁剪框选区域并执行学术翻译…"), context: `第 ${sel.pageNum} 页框选区域` };
  reader.results.translation = result;
  syncResult("translation");
  try {
    const res = await postJson("/api/reading/region-action", {
      paper_id: sel.paperId,
      page_num: sel.pageNum,
      bbox_1000: sel.bbox1000,
      action: "translate",
    });
    reader.translationCrop = res.crop;
    reader.translationPage = sel.pageNum;
    el("selectionTranslateInput").value = res.crop.extracted_text || "";
    renderTranslationCropPreview();
    updateTranslationSourceHint();
    result.html = formatTranslationHtml(res);
  } catch (err) {
    result.html = resultNote(`框选翻译失败：${err.message}`, true);
  } finally {
    result.pending = false;
    if (state.reader === reader) syncResult("translation");
  }
}

async function runRegionExplain(sel) {
  const reader = state.reader;
  if (!reader || reader.results.singleQa?.pending) return;
  const label = `讲解第 ${sel.pageNum} 页框选区域`;
  el("singlePaperQaInput").value = label;
  const result = { pending: true, html: resultNote("正在裁剪框选区域并结合上下文讲解…"), context: label };
  reader.results.singleQa = result;
  syncResult("singleQa");
  try {
    const res = await postJson("/api/reading/region-action", {
      paper_id: sel.paperId,
      page_num: sel.pageNum,
      bbox_1000: sel.bbox1000,
      action: "explain",
    });
    const cropMd = res.crop?.image_url ? `![第 ${sel.pageNum} 页框选区域](${res.crop.image_url})\n\n` : "";
    const mergedRes = {
      ...res,
      answer_markdown: `${cropMd}${res.answer_markdown}`,
    };
    result.html = renderQaResult(mergedRes, {
      topic_id: reader.paper.folder_id,
      paper_id: reader.paper.id,
      paper_ids: [reader.paper.id],
      page_num: sel.pageNum,
      crop_image_url: res.crop?.image_url || "",
      bbox_1000: sel.bbox1000,
    });
  } catch (err) {
    result.html = resultNote(`框选讲解失败：${err.message}`, true);
  } finally {
    result.pending = false;
    if (state.reader === reader) syncResult("singleQa");
  }
}

function runSelectionTranslation() {
  const reader = state.reader;
  const text = el("selectionTranslateInput").value.trim();
  if (!text && reader?.translationCrop) {
    return runRegionTranslation({
      paperId: reader.paper.id,
      pageNum: reader.translationCrop.page_num,
      bbox1000: reader.translationCrop.bbox_1000,
    });
  }
  if (!text) {
    showToast("请先选取或粘贴要翻译的文字");
    el("selectionTranslateInput").focus();
    return;
  }
  const target_lang = el("translateTargetLang")?.value || "auto";
  return runResult(
    "translation",
    "/api/reading/translate",
    { text, paper_id: reader.paper.id, page_num: reader.translationPage, target_lang },
    formatTranslationHtml,
    `原文：${text.length > 120 ? `${text.slice(0, 120)}…` : text}`
  );
}

async function saveCurrentTranslationSelectionAsNote() {
  if (!state.reader) return;
  const reader = state.reader;
  const text = el("selectionTranslateInput").value.trim();
  const crop = reader.translationCrop;
  if (!text && !crop) {
    showToast("请先在 PDF 中划选/框选，或输入需要保存的段落");
    return;
  }
  await performAction(async () => {
    const saved = await postJson("/api/notes", {
      source_type: "selection",
      selection_mode: crop ? "rect" : "text",
      topic_id: reader.paper.folder_id,
      paper_id: reader.paper.id,
      page_num: reader.translationPage || reader.page,
      selected_text: text,
      crop_image_url: crop?.image_url || "",
      bbox_1000: crop?.bbox_1000 || [],
    });
    switchReaderSubTab("notes");
    refreshTotalNotesBadge();
    loadTopics();
    await loadReaderNotes(saved.id);
    showToast("已保存为论文选区笔记");
  }, "保存笔记失败");
}

function askSinglePaperAboutSelection() {
  const text = el("selectionTranslateInput").value.trim();
  if (!text) {
    showToast("请先划选或输入一段原文");
    return;
  }
  const page = state.reader.translationPage;
  presetSingleQA(`请结合${page ? `第 ${page} 页` : "这篇论文的"}上下文解释这段话：「${text.replace(/\s+/g, " ")}」`, page);
}

function presetSingleQA(question, page = null) {
  state.reader.questionPage = page;
  switchReaderSubTab("paper-qa");
  el("singlePaperQaInput").value = question;
  el("singlePaperQaInput").focus();
}

// ==================== Markdown 渲染（支持表格、代码块、框选截图与双向溯源） ====================

function renderMarkdown(text, linkCitations = true) {
  const inline = (value) => {
    const tokens = /(!\[[^\]]*\]\([^)\n]+\)|`[^`\n]+`|\*\*[^*\n]+\*\*|\[P\d+-p\.?\d+\]|\[N\d+\])/g;
    return String(value ?? "")
      .split(tokens)
      .map((token, index) => {
        if (index % 2 === 0) return escapeHtml(token);
        const imgMatch = token.match(/^!\[([^\]]*)\]\(([^)\n]+)\)$/);
        if (imgMatch) {
          const alt = imgMatch[1] || "笔记插图";
          const url = imgMatch[2].trim();
          if (url.startsWith("/api/")) {
            return `<img src="${escapeHtml(url)}" alt="${escapeHtml(alt)}" onclick="openImageLightbox(${jsArg(url)}, ${jsArg(alt)})" />`;
          }
          return escapeHtml(token);
        }
        const rawCite = token.replace(/^`|`$/g, "");
        const pMatch = rawCite.match(/^\[P(\d+)-p\.?(\d+)\]$/);
        if (pMatch && linkCitations) {
          return `<button class="cite-jump-btn" onclick="jumpToEvidence(${Number(pMatch[1])}, ${Number(pMatch[2])})">P${Number(pMatch[1])}·第 ${Number(pMatch[2])} 页</button>`;
        }
        const nMatch = rawCite.match(/^\[N(\d+)\]$/);
        if (nMatch && linkCitations) {
          return `<button class="cite-jump-btn" onclick="openNoteById(${Number(nMatch[1])})">笔记 #${Number(nMatch[1])}</button>`;
        }
        if (token.startsWith("`")) return `<code>${escapeHtml(token.slice(1, -1))}</code>`;
        if (token.startsWith("**")) return `<strong>${inline(token.slice(2, -2))}</strong>`;
        return escapeHtml(token);
      })
      .join("");
  };

  const src = String(text ?? "").replace(/\r\n/g, "\n").trim();
  if (!src) return "";

  const segments = src.split(/(```[\s\S]*?```)/g);
  return segments
    .map((seg, idx) => {
      if (idx % 2 === 1) {
        const inner = seg.replace(/^```[^\n]*\n?/, "").replace(/```$/, "");
        return `<pre class="code-block"><code>${escapeHtml(inner)}</code></pre>`;
      }
      return seg
        .split(/\n\s*\n/)
        .filter((b) => b.trim())
        .map((block) => {
          const lines = block.split("\n");
          let html = "";
          let list = "";
          for (let i = 0; i < lines.length; i++) {
            const line = lines[i];
            if (
              line.trim().startsWith("|") &&
              i + 1 < lines.length &&
              /^\s*\|[\s\-:|]+\|\s*$/.test(lines[i + 1])
            ) {
              if (list) {
                html += `</${list}>`;
                list = "";
              }
              const parseRow = (rowLine) =>
                rowLine
                  .trim()
                  .replace(/^\||\|$/g, "")
                  .split("|")
                  .map((cell) => inline(cell.trim()));
              const headers = parseRow(lines[i]);
              i += 2;
              const bodyRows = [];
              while (i < lines.length && lines[i].trim().startsWith("|")) {
                bodyRows.push(parseRow(lines[i]));
                i++;
              }
              i--;
              html += `<table><thead><tr>${headers.map((h) => `<th>${h}</th>`).join("")}</tr></thead><tbody>${bodyRows
                .map((r) => `<tr>${r.map((c) => `<td>${c}</td>`).join("")}</tr>`)
                .join("")}</tbody></table>`;
              continue;
            }

            const heading = line.match(/^#{1,6}\s+(.+)$/);
            const item = line.match(/^\s*([-*]|\d+\.)\s+(.+)$/);
            const quote = line.match(/^>\s*(.*)$/);
            const nextList = item ? (item[1].endsWith(".") ? "ol" : "ul") : "";
            if (list && nextList !== list) html += `</${list}>`;
            if (nextList && nextList !== list) html += `<${nextList}>`;
            list = nextList;
            if (item) html += `<li>${inline(item[2])}</li>`;
            else if (heading) html += `<h3>${inline(heading[1])}</h3>`;
            else if (quote) html += `<blockquote class="semantic-quote">${inline(quote[1])}</blockquote>`;
            else if (line.trim()) html += `<p>${inline(line)}</p>`;
          }
          return html + (list ? `</${list}>` : "");
        })
        .join("");
    })
    .join("");
}

function registerSavableNotePayload(payload) {
  const key = `save_${++state.savableSeq}`;
  state.savablePayloads.set(key, payload);
  if (state.savablePayloads.size > 120) {
    const oldest = state.savablePayloads.keys().next().value;
    state.savablePayloads.delete(oldest);
  }
  return key;
}

async function saveGeneratedResultAsNote(saveKey, button) {
  const payload = state.savablePayloads.get(saveKey);
  if (!payload) {
    showToast("当前结果已过期，请重新生成后再保存");
    return;
  }
  let succeeded = false;
  await performAction(async () => {
    const saved = await postJson("/api/notes", payload);
    succeeded = true;
    refreshTotalNotesBadge();
    loadTopics();
    if (state.reader && (saved.paper_id === state.reader.paper.id || saved.paper_ids.includes(state.reader.paper.id))) {
      loadReaderNotes();
    }
    showToast(`已保存笔记：《${saved.title}》`);
  }, "保存笔记失败", button);
  if (succeeded && button) {
    button.textContent = "已存为笔记";
    button.disabled = true;
  }
}

function renderCitationCards(citations) {
  if (!citations || !citations.length) {
    return resultNote("暂无可定位的原文出处。");
  }
  return `
    <div class="citations-list">
      ${citations
        .map((c) => {
          const badgeColor =
            c.status === "verified"
              ? "tag-ok"
              : c.status === "weak_support"
              ? "tag-warn"
              : "tag-err";
          return `
            <div class="citation-card">
              <div class="semantic-item-head">
                <strong>${escapeHtml(c.paper_title)} · 第 ${escapeHtml(c.page)} 页</strong>
                <span class="tag ${badgeColor}">${escapeHtml(c.status_label)} (${Math.round((c.support_score || 0) * 100)}%)</span>
              </div>
              ${c.claim ? `<div style="color:#334155;margin-bottom:5px;">支撑论断：${escapeHtml(c.claim)}</div>` : ""}
              <div class="semantic-quote" style="margin-bottom:8px;">原文摘录：${escapeHtml(c.quote || "无")}</div>
              ${
                c.status !== "invalid_target"
                  ? `<button class="cite-jump-btn" onclick="jumpToEvidence(${c.paper_id}, ${c.page}, ${jsArg(c.quote || "")})">定位原文</button>`
                  : ""
              }
            </div>
          `;
        })
        .join("")}
    </div>
  `;
}

function renderMatchedNotesCards(notes) {
  if (!notes || !notes.length) return "";
  return `
    <h2>关联个人笔记依据</h2>
    <div class="citations-list">
      ${notes
        .map(
          (n) => `
        <div class="citation-card">
          <div class="semantic-item-head">
            <strong>[N${n.id}] ${escapeHtml(n.title)}</strong>
            <span class="tag">${escapeHtml(n.source_label)} · ${escapeHtml(n.topic_name)}</span>
          </div>
          <div style="font-size:12.5px;color:#475569;margin:4px 0 8px;">${escapeHtml(n.excerpt)}</div>
          <div class="action-group">
            <button class="cite-jump-btn" onclick="openNoteById(${n.id})">查看该条笔记</button>
            ${
              n.paper_id && n.page_num
                ? `<button class="cite-jump-btn" onclick="jumpToEvidence(${n.paper_id}, ${n.page_num}, ${jsArg(n.selected_text || "")})">原文第 ${n.page_num} 页</button>`
                : ""
            }
          </div>
        </div>`
        )
        .join("")}
    </div>
  `;
}

const resultPanels = {
  translation: { area: "selectionTranslateResult", button: "runTransBtn", label: "翻译", reader: true },
  singleQa: { area: "singlePaperQaResult", button: "singlePaperQaBtn", label: "问答", reader: true },
  folderQa: {
    area: "folderQaResultArea", button: "folderQaBtn", label: "问答", scope: "folderQaScopeSelect",
    hint: "folderQaScopeHint", minimum: 1, intro: "围绕本专题多篇论文与个人笔记提问，回答附带可点击核查的页码出处。",
  },
  compare: {
    area: "compareResultArea", button: "compareSubmitBtn", label: "对比", scope: "compareScopeSelect",
    hint: "compareScopeHint", minimum: 2, intro: "横向比较研究问题、方法架构、数据集指标与局限，支持一键保存为专题笔记。",
  },
};

function resultNote(message, error = false) {
  return `<p class="result-note${error ? " error-text" : ""}">${escapeHtml(message)}</p>`;
}

function updateAnalysisActions() {
  for (const kind of ["compare", "folderQa"]) {
    const panel = resultPanels[kind];
    const selected = el(panel.scope).value === "selected";
    const count = selected ? state.selectedPaperIds.size : state.folder.paperCount;
    el(panel.button).disabled = (count ?? 0) < panel.minimum || Boolean(state.folder.results[kind]?.pending);
    el(panel.hint).textContent = count === null ? "正在确认论文范围…"
      : `${selected ? "已勾选" : "当前专题共"} ${count} 篇${count < panel.minimum
        ? ` · ${panel.label}至少需要 ${panel.minimum} 篇论文${selected ? "，可返回文献列表勾选" : ""}`
        : " · 仅已完成解析的论文可纳入分析"}`;
  }
}

function syncResult(kind) {
  const panel = resultPanels[kind];
  const context = panel.reader ? state.reader : state.folder;
  const result = context?.results[kind];
  const area = el(panel.area);
  area.innerHTML = result
    ? `${result.context ? `<p class="result-context">${escapeHtml(result.context)}</p>` : ""}${result.html}`
    : panel.intro ? `<div class="blank-slate"><h2>${kind === "compare" ? "跨论文对比" : "专题问答"}</h2><p>${panel.intro}</p></div>` : "";
  area.setAttribute("aria-busy", String(Boolean(result?.pending)));
  if (panel.reader) el(panel.button).disabled = Boolean(result?.pending);
  else updateAnalysisActions();
}

async function runResult(kind, url, payload, render, contextLabel = "") {
  const panel = resultPanels[kind];
  const context = panel.reader ? state.reader : state.folder;
  if (context.results[kind]?.pending) return;
  const result = { pending: true, html: resultNote(`正在${panel.label}，请稍候…`), context: contextLabel };
  context.results[kind] = result;
  syncResult(kind);
  try {
    result.html = render(await postJson(url, payload));
  } catch (err) {
    result.html = resultNote(`${panel.label}失败：${err.message}`, true);
  } finally {
    result.pending = false;
    if (context === (panel.reader ? state.reader : state.folder)) syncResult(kind);
  }
}

function folderAnalysisScope(kind) {
  const panel = resultPanels[kind];
  const scope = el(panel.scope).value;
  const paperIds = scope === "selected" ? Array.from(state.selectedPaperIds) : [];
  const count = scope === "selected" ? paperIds.length : state.folder.paperCount;
  if (!state.currentTopicId || (count ?? 0) < panel.minimum) {
    showToast(`${panel.label}至少需要 ${panel.minimum} 篇论文，请调整范围`);
    return null;
  }
  return {
    payload: { topic_id: state.currentTopicId, scope_type: scope, paper_ids: paperIds },
    label: scope === "selected"
      ? `已勾选 ${count} 篇：${paperIds.map((id) => state.folder.paperTitles.get(id)).join("、")}`
      : `当前专题全部论文（${count} 篇）`,
  };
}

function readQuestion(id) {
  const input = el(id);
  const question = input.value.trim();
  if (!question) {
    showToast("请输入问题");
    input.focus();
  }
  return question;
}

function runFolderQA() {
  const scope = folderAnalysisScope("folderQa");
  if (!scope) return;
  const question = readQuestion("folderQaInput");
  if (!question) return;
  const includeNotes = Boolean(el("folderQaIncludeNotes")?.checked);
  const topicId = state.currentTopicId;
  return runResult(
    "folderQa",
    "/api/analysis/qa",
    { ...scope.payload, question, include_notes: includeNotes },
    (res) =>
      renderQaResult(res, {
        topic_id: topicId,
        paper_ids: res.coverage?.ready_paper_ids || scope.payload.paper_ids || [],
      }),
    `${scope.label}\n问题：${question}`
  );
}

function runSinglePaperQA() {
  const question = readQuestion("singlePaperQaInput");
  if (!question) return;
  const { paper, questionPage } = state.reader;
  const includeNotes = Boolean(el("singleQaIncludeNotes")?.checked);
  return runResult(
    "singleQa",
    "/api/analysis/qa",
    {
      topic_id: paper.folder_id,
      scope_type: "single",
      paper_ids: [paper.id],
      focus_page: questionPage,
      include_notes: includeNotes,
      question,
    },
    (res) =>
      renderQaResult(res, {
        topic_id: paper.folder_id,
        paper_id: paper.id,
        paper_ids: [paper.id],
        page_num: questionPage || (res.citations?.[0]?.page ?? null),
      }),
    `问题：${question}`
  );
}

function renderCoverage(res) {
  if (!res.coverage) return "";
  const skipped = res.coverage.skipped_papers || [];
  return `<div class="verification-banner ${escapeHtml(res.verification.overall_level)}">
    <strong>原文核验</strong>
    <p>已纳入 ${res.coverage.covered_count}/${res.coverage.requested_count} 篇论文。${escapeHtml(res.verification.message)}</p>
    ${skipped.length ? `<p>未纳入：${skipped.map((p) => escapeHtml(p.title)).join("、")}</p>` : ""}
  </div>`;
}

function buildQaNoteMarkdown(question, answerMarkdown, citations) {
  const citeLines = (citations || [])
    .filter((c) => c.paper_id && c.page)
    .map((c) => `- **《${c.paper_title}》第 ${c.page} 页** \`[P${c.paper_id}-p.${c.page}]\`：${(c.quote || "").replace(/\s+/g, " ")}`);
  return [
    `> **问题**：${question}`,
    answerMarkdown,
    citeLines.length ? `### 原文引用摘录\n${citeLines.join("\n")}` : "",
  ]
    .filter(Boolean)
    .join("\n\n");
}

function renderQaResult(res, saveMeta = {}) {
  const trace = res.agent_trace || {};
  const tools = (trace.tool_calls || []).map((item) => escapeHtml(item.tool)).join("、");
  const saveKey = registerSavableNotePayload({
    source_type: "qa",
    title: res.question || "AI 问答记录",
    question: res.question || "",
    content_markdown: buildQaNoteMarkdown(res.question || "", res.answer_markdown || "", res.citations || []),
    topic_id: saveMeta.topic_id ?? state.currentTopicId,
    paper_id: saveMeta.paper_id ?? null,
    paper_ids: saveMeta.paper_ids || (res.coverage?.ready_paper_ids ?? []),
    page_num: saveMeta.page_num ?? null,
    crop_image_url: saveMeta.crop_image_url || "",
    bbox_1000: saveMeta.bbox_1000 || [],
    citations: res.citations || [],
  });

  return `
    <div class="panel-card">
      <div class="panel-card-header">
        <h2>回答</h2>
        <button class="btn btn-sm" onclick="saveGeneratedResultAsNote('${saveKey}', this)">保存为笔记</button>
      </div>
      <div class="panel-card-body markdown-body">${renderMarkdown(res.answer_markdown, true)}</div>
    </div>
    ${renderCoverage(res)}
    ${renderMatchedNotesCards(res.matched_notes)}
    <h2>原文出处</h2>
    ${renderCitationCards(res.citations)}
    ${trace.prompt_used ? `<details class="trace"><summary>查看处理过程</summary>
      <p>提示词：${escapeHtml(trace.prompt_used)}；工具：${tools || "无"}。</p></details>` : ""}
  `;
}

function buildComparisonNoteMarkdown(res, topicName) {
  const comp = res.experimental_comparability || {};
  const escapeCell = (val) => String(val || "—").replace(/\|/g, "｜").replace(/\s+/g, " ").trim().slice(0, 160);
  const tableHeader = "| 论文 | 研究问题 | 核心方法 | 创新点 | 模型架构 | 数据集 | 指标与结果 | 优势 | 局限性 |\n| --- | --- | --- | --- | --- | --- | --- | --- | --- |";
  const tableRows = (res.comparison_rows || []).map(
    (r) =>
      `| [P${r.paper_id}] ${escapeCell(r.paper_title)} | ${escapeCell(r.research_problem)} | ${escapeCell(r.core_method)} | ${escapeCell(r.innovation)} | ${escapeCell(r.architecture)} | ${escapeCell(r.dataset)} | ${escapeCell(r.evaluation)} | ${escapeCell(r.advantages)} | ${escapeCell(r.limitations)} |`
  );

  return [
    `> **对比专题**：${topicName || "当前专题"} · 共纳入 ${(res.comparison_rows || []).length} 篇论文`,
    `### 实验可比性结论\n\n**${comp.is_directly_comparable ? "具备直接对比条件" : "不宜直接简单排名"}**：${comp.analysis || ""}`,
    `### 跨论文统一语义字段对比表\n\n${tableHeader}\n${tableRows.join("\n")}`,
    `### 综合综述与脉络分析\n\n${res.synthesis_markdown || ""}`,
  ].join("\n\n");
}

function runCrossComparison() {
  const scope = folderAnalysisScope("compare");
  if (!scope) return;
  const focus = el("compareFocusInput").value.trim();
  const payload = focus ? { ...scope.payload, focus_aspect: focus } : scope.payload;
  const topicId = state.currentTopicId;
  return runResult(
    "compare",
    "/api/analysis/compare",
    payload,
    (res) => renderComparison(res, topicId),
    focus ? `${scope.label}\n对比重点：${focus}` : scope.label
  );
}

function renderComparison(res, topicId = state.currentTopicId) {
  const comp = res.experimental_comparability || {};
  const topicObj = state.topics.find((t) => t.id === topicId);
  const paperNames = (res.comparison_rows || []).map((r) => r.paper_title).slice(0, 2).join(" 与 ");
  const defaultTitle = paperNames ? `${paperNames} 等跨论文方法对比` : `${topicObj?.name || "专题"} 跨论文对比分析`;
  const saveKey = registerSavableNotePayload({
    source_type: "comparison",
    title: defaultTitle.slice(0, 110),
    content_markdown: buildComparisonNoteMarkdown(res, topicObj?.name || ""),
    topic_id: topicId,
    paper_ids: (res.comparison_rows || []).map((r) => r.paper_id),
    citations: res.citations || [],
  });

  function cellWithEvidence(row, fieldKey) {
    const val = row[fieldKey] || "未提取";
    const ev = (row.field_evidences || {})[fieldKey];
    const jumpBtn =
      ev && ev.page
        ? `<div style="margin-top:4px;"><button class="cite-jump-btn" onclick="jumpToEvidence(${row.paper_id}, ${ev.page}, ${jsArg(ev.quote || "")})">第 ${ev.page} 页原文</button></div>`
        : "";
    return `<div>${escapeHtml(val)}</div>${jumpBtn}`;
  }

  const rowsHtml = (res.comparison_rows || [])
    .map((r) => {
      const mfCell =
        r.has_main_figure && r.main_figure_url
          ? `<button class="figure-preview" aria-label="查看 ${escapeHtml(r.paper_title)} 的主图"
                  onclick="openImageLightbox(${jsArg(r.main_figure_url)}, ${jsArg(r.paper_title + " - 核心主图")})">
                  <img class="matrix-thumb" src="${escapeHtml(r.main_figure_url)}" alt="核心主图" /></button>`
          : `<span style="color:#94a3b8;font-size:11.5px;">未提取主图</span>`;
      return `
        <tr>
          <td style="font-weight:700;min-width:155px;">[P${escapeHtml(r.paper_id)}] ${escapeHtml(r.paper_title)}<div style="font-size:11.5px;color:#64748b;margin-top:3px;">${escapeHtml(r.year || "")}</div></td>
          <td style="width:140px;">${mfCell}</td>
          <td style="min-width:160px;">${cellWithEvidence(r, "research_problem")}</td>
          <td style="min-width:160px;">${cellWithEvidence(r, "motivation")}</td>
          <td style="min-width:180px;">${cellWithEvidence(r, "core_method")}</td>
          <td style="min-width:160px;">${cellWithEvidence(r, "innovation")}</td>
          <td style="min-width:160px;">${cellWithEvidence(r, "architecture")}</td>
          <td style="min-width:140px;">${cellWithEvidence(r, "dataset")}</td>
          <td style="min-width:170px;">${cellWithEvidence(r, "evaluation")}</td>
          <td style="min-width:150px;">${cellWithEvidence(r, "advantages")}</td>
          <td style="min-width:150px;">${cellWithEvidence(r, "limitations")}</td>
        </tr>
      `;
    })
    .join("");

  return `
    <div style="display:flex;justify-content:space-between;align-items:center;gap:12px;margin-bottom:12px;flex-wrap:wrap;">
      <strong>跨论文分析结果</strong>
      <button class="btn btn-primary btn-sm" onclick="saveGeneratedResultAsNote('${saveKey}', this)">保存为专题笔记</button>
    </div>

    ${renderCoverage(res)}

    <div class="section-box">
      <h2>实验是否可直接比较</h2>
      <p class="tag ${comp.is_directly_comparable ? "tag-ok" : "tag-warn"}">${comp.is_directly_comparable ? "具备直接对比条件" : "不宜直接比较排名"}</p>
      <div class="prose-text">${escapeHtml(comp.analysis || "")}</div>
    </div>

    <h2 id="comparisonMatrixTitle">逐项对比</h2>
    <p class="field-hint">横向滚动查看完整表格。</p>
    <div class="matrix-wrap" role="region" aria-labelledby="comparisonMatrixTitle" tabindex="0">
      <table class="matrix-table">
        <thead>
          <tr>
            <th>论文</th>
            <th>核心主图</th>
            <th>Research Problem<br/>研究问题</th>
            <th>Motivation<br/>研究动机</th>
            <th>Core Method<br/>核心方法</th>
            <th>Innovation<br/>创新点</th>
            <th>Architecture<br/>模型架构</th>
            <th>Dataset<br/>数据集</th>
            <th>Evaluation<br/>指标与实验结果</th>
            <th>Advantages<br/>方法优势</th>
            <th>Limitations<br/>局限性</th>
          </tr>
        </thead>
        <tbody>${rowsHtml || `<tr><td colspan="11" style="text-align:center;">暂无对比数据</td></tr>`}</tbody>
      </table>
    </div>

    <div class="panel-card">
      <div class="panel-card-header"><h2>对比综述</h2></div>
      <div class="panel-card-body">
        <div class="markdown-body">${renderMarkdown(res.synthesis_markdown, true)}</div>
      </div>
    </div>

    <h2>原文出处</h2>
    ${renderCitationCards(res.citations)}
  `;
}

// ==================== 阅读器内「个人笔记」Tab ====================

async function loadReaderNotes(autoEditNoteId = null) {
  if (!state.reader) return;
  const paperId = state.reader.paper.id;
  try {
    const notes = await apiFetch(`/api/notes?paper_id=${paperId}`);
    if (state.reader?.paper.id !== paperId) return;
    state.readerNotes = notes;
    el("readerNotesCount").textContent = notes.length ? `(${notes.length})` : "";
    if (autoEditNoteId) {
      const target = notes.find((n) => n.id === autoEditNoteId);
      if (target) {
        state.editingReaderNote = { mode: "edit", note: target, tab: "edit" };
      }
    }
    renderReaderNotesPane();
  } catch (err) {
    el("readerNotesList").innerHTML = resultNote(`无法加载本篇笔记：${err.message}`, true);
  }
}

function openReaderNoteComposer() {
  if (!state.reader) return;
  state.editingReaderNote = {
    mode: "create",
    tab: "edit",
    note: {
      title: "",
      content_markdown: "",
      source_type: "manual",
      source_label: "个人阅读笔记",
      topic_id: state.reader.paper.folder_id,
      paper_id: state.reader.paper.id,
      page_num: state.reader.page,
      tags: [],
      selected_text: "",
      crop_image_url: "",
    },
  };
  renderReaderNotesPane();
  el("readerNoteTitleInput")?.focus();
}

function editReaderNote(noteId) {
  const target = state.readerNotes.find((n) => n.id === noteId);
  if (!target) return;
  state.editingReaderNote = { mode: "edit", note: target, tab: "edit" };
  renderReaderNotesPane();
  el("readerNoteMdInput")?.focus();
}

function cancelReaderNoteEdit() {
  state.editingReaderNote = null;
  renderReaderNotesPane();
}

function switchReaderNoteEditorTab(tab) {
  if (!state.editingReaderNote) return;
  state.editingReaderNote.draftTitle = el("readerNoteTitleInput")?.value ?? state.editingReaderNote.note.title;
  state.editingReaderNote.draftTags = el("readerNoteTagsInput")?.value ?? (state.editingReaderNote.note.tags || []).join(", ");
  state.editingReaderNote.draftPage = el("readerNotePageInput")?.value ?? (state.editingReaderNote.note.page_num || "");
  state.editingReaderNote.draftMd = el("readerNoteMdInput")?.value ?? state.editingReaderNote.note.content_markdown;
  state.editingReaderNote.tab = tab;
  renderReaderNotesPane();
}

async function saveReaderNoteForm(button) {
  const ed = state.editingReaderNote;
  if (!ed || !state.reader) return;
  const title = (el("readerNoteTitleInput")?.value ?? ed.draftTitle ?? "").trim();
  const content_markdown = el("readerNoteMdInput")?.value ?? ed.draftMd ?? "";
  const rawPage = (el("readerNotePageInput")?.value ?? ed.draftPage ?? "").trim();
  const page_num = rawPage ? Math.max(1, parseInt(rawPage, 10) || 1) : null;
  const tags = String(el("readerNoteTagsInput")?.value ?? ed.draftTags ?? "")
    .split(/[,，]/)
    .map((t) => t.trim())
    .filter(Boolean);

  if (!title && !content_markdown.trim() && !ed.note.selected_text) {
    showToast("请填写笔记标题或 Markdown 内容");
    return;
  }

  await performAction(async () => {
    if (ed.mode === "create") {
      await postJson("/api/notes", {
        title,
        content_markdown,
        source_type: "manual",
        topic_id: state.reader.paper.folder_id,
        paper_id: state.reader.paper.id,
        page_num,
        tags,
      });
      showToast("笔记已创建");
    } else {
      await apiFetch(`/api/notes/${ed.note.id}`, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          title: title || ed.note.title,
          content_markdown,
          page_num,
          tags,
        }),
      });
      showToast("笔记已保存");
    }
    state.editingReaderNote = null;
    refreshTotalNotesBadge();
    loadTopics();
    await loadReaderNotes();
  }, "保存笔记失败", button);
}

async function deleteReaderNoteById(noteId, button) {
  if (!confirm("确定删除这条个人笔记吗？")) return;
  await performAction(async () => {
    await apiFetch(`/api/notes/${noteId}`, { method: "DELETE" });
    if (state.editingReaderNote?.note?.id === noteId) state.editingReaderNote = null;
    refreshTotalNotesBadge();
    loadTopics();
    await loadReaderNotes();
    showToast("笔记已删除");
  }, "删除笔记失败", button);
}

function renderReaderNotesPane() {
  const wrap = el("readerNoteComposerWrap");
  const listEl = el("readerNotesList");
  if (!wrap || !listEl || !state.reader) return;

  const ed = state.editingReaderNote;
  if (ed) {
    const n = ed.note;
    const curTitle = ed.draftTitle ?? n.title ?? "";
    const curTags = ed.draftTags ?? (n.tags || []).join(", ");
    const curPage = ed.draftPage ?? (n.page_num ?? "");
    const curMd = ed.draftMd ?? n.content_markdown ?? "";
    const isPreview = ed.tab === "preview";

    wrap.hidden = false;
    wrap.innerHTML = `
      <div class="note-editor-box">
        <div class="section-box-header">
          <strong>${ed.mode === "create" ? "新建本篇笔记" : "编辑笔记"}</strong>
          <span class="tag">${escapeHtml(n.source_label || "个人阅读笔记")}</span>
        </div>
        ${n.selected_text ? `<div class="semantic-quote" style="margin-bottom:10px;"><strong>关联选区原文：</strong>${escapeHtml(n.selected_text)}</div>` : ""}
        <div class="form-stack">
          <div class="form-field">
            <label for="readerNoteTitleInput">笔记标题</label>
            <input id="readerNoteTitleInput" type="text" placeholder="输入简明标题（留空将自动从内容提取）" value="${escapeHtml(curTitle)}" />
          </div>
          <div style="display:grid;grid-template-columns:110px 1fr;gap:8px;">
            <div class="form-field">
              <label for="readerNotePageInput">关联页码</label>
              <input id="readerNotePageInput" type="number" min="1" max="${state.reader.paper.page_count}" placeholder="可选" value="${escapeHtml(curPage)}" />
            </div>
            <div class="form-field">
              <label for="readerNoteTagsInput">标签（逗号分隔）</label>
              <input id="readerNoteTagsInput" type="text" placeholder="例如：核心方法, 公式推导, 待验证" value="${escapeHtml(curTags)}" />
            </div>
          </div>
          <div class="form-field">
            <div class="md-editor-toolbar">
              <label for="readerNoteMdInput">个人批注与笔记正文（支持 Markdown）</label>
              <div class="mode-switch">
                <button type="button" class="mode-btn ${!isPreview ? "active" : ""}" onclick="switchReaderNoteEditorTab('edit')">编辑</button>
                <button type="button" class="mode-btn ${isPreview ? "active" : ""}" onclick="switchReaderNoteEditorTab('preview')">预览</button>
              </div>
            </div>
            ${
              isPreview
                ? `<div class="note-md-preview markdown-body">${renderMarkdown(curMd, true) || '<span class="field-hint">暂无内容</span>'}</div>`
                : `<textarea id="readerNoteMdInput" class="note-md-textarea" rows="6" placeholder="使用 Markdown 记录你的推导、批注、疑问或研究想法…">${escapeHtml(curMd)}</textarea>`
            }
          </div>
          <div class="action-group" style="justify-content:flex-end;">
            <button type="button" class="btn btn-sm" onclick="cancelReaderNoteEdit()">取消</button>
            <button type="button" class="btn btn-sm btn-primary" onclick="saveReaderNoteForm(this)">保存笔记</button>
          </div>
        </div>
      </div>
    `;
  } else {
    wrap.hidden = true;
    wrap.innerHTML = "";
  }

  if (!state.readerNotes.length) {
    listEl.innerHTML = `<div class="blank-slate" style="padding:28px 14px;">
      <h2>暂无本篇笔记</h2>
      <p>在左侧 PDF 中选择文字或拖动矩形框选公式图表后点击「笔记」，或点击上方「新建笔记」。</p>
    </div>`;
    return;
  }

  listEl.innerHTML = state.readerNotes
    .map(
      (n) => `
      <article class="panel-card">
        <div class="panel-card-header">
          <div>
            <h2 style="font-size:14.5px;">${escapeHtml(n.title)}</h2>
            <div style="font-size:12px;color:var(--text-muted);margin-top:2px;">
              ${escapeHtml(n.source_label)}
              ${n.tags.length ? " · " + n.tags.map((t) => escapeHtml(t)).join(" / ") : ""}
            </div>
          </div>
          <div class="action-group">
            ${
              n.page_num
                ? `<button class="cite-jump-btn" onclick="jumpToEvidence(${state.reader.paper.id}, ${n.page_num}, ${jsArg(n.selected_text || "")})">定位第 ${n.page_num} 页</button>`
                : ""
            }
            <button class="text-link-btn" onclick="editReaderNote(${n.id})">编辑</button>
            <button class="text-link-btn" style="color:var(--danger);" onclick="deleteReaderNoteById(${n.id}, this)">删除</button>
          </div>
        </div>
        <div class="panel-card-body">
          <div class="markdown-body">${renderMarkdown(n.content_markdown, true)}</div>
        </div>
      </article>`
    )
    .join("");
}

// ==================== 专题笔记管理与个人笔记 RAG 问答页面 ====================

function switchNotesMode(mode) {
  state.notesMode = mode;
  document.querySelectorAll("[data-nmode]").forEach((btn) => setCurrent(btn, btn.dataset.nmode === mode, "aria-pressed"));
  el("notesStage").querySelectorAll(".folder-subview").forEach((panel) => panel.classList.toggle("active", panel.id === `nmode-${mode}`));
  if (mode === "qa" && !state.notesQaResultHtml) {
    el("notesQaResultArea").innerHTML = `<div class="blank-slate">
      <h2>基于个人笔记的 RAG 问答</h2>
      <p>围绕你在各专题积累的阅读笔记、选区批注、AI 回答与跨论文对比成果提问，串联知识脉络与原文出处。</p>
    </div>`;
  }
}

function scheduleNotesReload() {
  clearTimeout(state.notesSearchTimer);
  state.notesSearchTimer = setTimeout(loadGlobalNotes, 200);
}

async function loadGlobalNotes() {
  const kw = el("notesSearchInput")?.value.trim() || "";
  const topicId = el("notesTopicFilter")?.value || "";
  const sourceType = el("notesSourceFilter")?.value || "";

  const q = new URLSearchParams();
  if (topicId) q.set("topic_id", topicId);
  if (sourceType) q.set("source_type", sourceType);
  if (kw) q.set("keyword", kw);

  try {
    const notes = await apiFetch(`/api/notes?${q.toString()}`);
    state.globalNotes = notes;
    el("notesFilterCount").textContent = `共 ${notes.length} 条笔记`;
    if (state.selectedGlobalNoteId && !notes.some((n) => n.id === state.selectedGlobalNoteId) && !state.editingGlobalNote) {
      state.selectedGlobalNoteId = null;
    }
    renderGlobalNotesStage();
  } catch (err) {
    el("notesListContainer").innerHTML = resultNote(`无法加载个人笔记：${err.message}`, true);
  }
}

async function openNoteById(noteId) {
  await openPersonalNotesStage(null);
  switchNotesMode("manage");
  el("notesTopicFilter").value = "";
  el("notesSourceFilter").value = "";
  el("notesSearchInput").value = "";
  await loadGlobalNotes();
  selectGlobalNote(noteId);
}

function selectGlobalNote(noteId) {
  state.selectedGlobalNoteId = noteId;
  state.editingGlobalNote = null;
  renderGlobalNotesStage();
}

function closeGlobalNoteDetail() {
  state.selectedGlobalNoteId = null;
  state.editingGlobalNote = null;
  renderGlobalNotesStage();
}

async function openGlobalNoteComposer() {
  switchNotesMode("manage");
  const defaultTopicId = el("notesTopicFilter")?.value
    ? Number(el("notesTopicFilter").value)
    : state.currentTopicId;
  const allPapers = await apiFetch("/api/papers");
  state.allPapersCache = allPapers;
  state.editingGlobalNote = {
    mode: "create",
    tab: "edit",
    note: {
      title: "",
      content_markdown: "",
      source_type: "manual",
      source_label: "个人阅读笔记",
      topic_id: defaultTopicId,
      paper_id: null,
      page_num: null,
      tags: [],
    },
  };
  renderGlobalNotesStage();
  el("globalNoteTitleInput")?.focus();
}

async function startEditGlobalNote(noteId) {
  const note = state.globalNotes.find((n) => n.id === noteId);
  if (!note) return;
  const allPapers = await apiFetch("/api/papers");
  state.allPapersCache = allPapers;
  state.selectedGlobalNoteId = noteId;
  state.editingGlobalNote = { mode: "edit", tab: "edit", note };
  renderGlobalNotesStage();
  el("globalNoteMdInput")?.focus();
}

function switchGlobalNoteEditorTab(tab) {
  const ed = state.editingGlobalNote;
  if (!ed) return;
  ed.draftTitle = el("globalNoteTitleInput")?.value ?? ed.note.title;
  ed.draftTopicId = el("globalNoteTopicSelect")?.value ?? String(ed.note.topic_id ?? "");
  ed.draftPaperId = el("globalNotePaperSelect")?.value ?? String(ed.note.paper_id ?? "");
  ed.draftPage = el("globalNotePageInput")?.value ?? (ed.note.page_num ?? "");
  ed.draftTags = el("globalNoteTagsInput")?.value ?? (ed.note.tags || []).join(", ");
  ed.draftMd = el("globalNoteMdInput")?.value ?? ed.note.content_markdown;
  ed.tab = tab;
  renderGlobalNotesStage();
}

async function saveGlobalNoteForm(button) {
  const ed = state.editingGlobalNote;
  if (!ed) return;
  const title = (el("globalNoteTitleInput")?.value ?? ed.draftTitle ?? "").trim();
  const rawTopic = el("globalNoteTopicSelect")?.value ?? ed.draftTopicId ?? "";
  const rawPaper = el("globalNotePaperSelect")?.value ?? ed.draftPaperId ?? "";
  const rawPage = String(el("globalNotePageInput")?.value ?? ed.draftPage ?? "").trim();
  const tags = String(el("globalNoteTagsInput")?.value ?? ed.draftTags ?? "")
    .split(/[,，]/)
    .map((t) => t.trim())
    .filter(Boolean);
  const content_markdown = el("globalNoteMdInput")?.value ?? ed.draftMd ?? "";

  if (!title && !content_markdown.trim()) {
    showToast("请填写笔记标题或正文内容");
    return;
  }

  const topic_id = rawTopic ? Number(rawTopic) : null;
  const paper_id = rawPaper ? Number(rawPaper) : null;
  const page_num = rawPage ? Math.max(1, parseInt(rawPage, 10) || 1) : null;

  await performAction(async () => {
    let saved;
    if (ed.mode === "create") {
      saved = await postJson("/api/notes", {
        title,
        content_markdown,
        source_type: "manual",
        topic_id,
        paper_id,
        page_num,
        tags,
      });
      showToast("个人笔记已创建");
    } else {
      saved = await apiFetch(`/api/notes/${ed.note.id}`, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          title: title || ed.note.title,
          content_markdown,
          topic_id,
          paper_id,
          page_num,
          tags,
        }),
      });
      showToast("笔记修改已保存");
    }
    state.editingGlobalNote = null;
    state.selectedGlobalNoteId = saved.id;
    refreshTotalNotesBadge();
    loadTopics();
    await loadGlobalNotes();
  }, "保存笔记失败", button);
}

async function deleteGlobalNoteById(noteId, button) {
  if (!confirm("确定删除这条笔记吗？此操作不可恢复。")) return;
  await performAction(async () => {
    await apiFetch(`/api/notes/${noteId}`, { method: "DELETE" });
    if (state.selectedGlobalNoteId === noteId) state.selectedGlobalNoteId = null;
    state.editingGlobalNote = null;
    refreshTotalNotesBadge();
    loadTopics();
    await loadGlobalNotes();
    showToast("笔记已删除");
  }, "删除笔记失败", button);
}

function renderNoteProvenanceFooter(n) {
  if (n.paper_id && n.paper_title) {
    const pagePart = n.page_num ? ` · 第 ${n.page_num} 页` : "";
    return `
      <span>关联论文：${escapeHtml(n.paper_title.slice(0, 44))}${n.paper_title.length > 44 ? "…" : ""}${pagePart}</span>
      <button class="cite-jump-btn" onclick="event.stopPropagation(); jumpToEvidence(${n.paper_id}, ${n.page_num || 1}, ${jsArg(n.selected_text || "")})">原文定位</button>
    `;
  }
  if (n.linked_papers && n.linked_papers.length > 1) {
    return `<span>关联 ${n.linked_papers.length} 篇论文</span>`;
  }
  if (n.linked_papers && n.linked_papers.length === 1) {
    const lp = n.linked_papers[0];
    return `
      <span>关联论文：${escapeHtml(lp.title.slice(0, 44))}</span>
      <button class="cite-jump-btn" onclick="event.stopPropagation(); openPaperDetail(${lp.id})">打开论文</button>
    `;
  }
  return `<span>专题通用笔记</span>`;
}

function renderGlobalNotesStage() {
  const listPane = el("notesListContainer");
  const detailPane = el("globalNoteDetailPane");
  const masterDetail = el("notesMasterDetail");

  if (!state.globalNotes.length) {
    listPane.innerHTML = `<div class="blank-slate">
      <h2>当前筛选条件下暂无笔记</h2>
      <p>可点击右上角「新建笔记」，或在论文阅读器中划选原文、保存 AI 回答及跨论文对比成果。</p>
      <button class="btn btn-primary" onclick="openGlobalNoteComposer()">新建第一条笔记</button>
    </div>`;
  } else {
    listPane.innerHTML = state.globalNotes
      .map((n) => {
        const isSelected = state.selectedGlobalNoteId === n.id;
        return `
          <article class="note-card ${isSelected ? "selected" : ""}" onclick="selectGlobalNote(${n.id})">
            <h2 class="note-card-title">${escapeHtml(n.title)}</h2>
            <div class="note-card-meta">
              <span>${escapeHtml(n.source_label)} · ${escapeHtml(n.topic_name)}</span>
              ${n.tags.map((t) => `<span class="tag">${escapeHtml(t)}</span>`).join("")}
            </div>
            <p class="note-card-excerpt">${escapeHtml(n.excerpt || "（无摘要内容）")}</p>
            <div class="note-card-footer">
              ${renderNoteProvenanceFooter(n)}
            </div>
          </article>
        `;
      })
      .join("");
  }

  const ed = state.editingGlobalNote;
  const activeNote = state.globalNotes.find((n) => n.id === state.selectedGlobalNoteId);

  if (!ed && !activeNote) {
    detailPane.hidden = true;
    masterDetail.classList.add("no-selection");
    return;
  }

  detailPane.hidden = false;
  masterDetail.classList.remove("no-selection");

  if (ed) {
    const n = ed.note;
    const curTitle = ed.draftTitle ?? n.title ?? "";
    const curTopicId = ed.draftTopicId ?? String(n.topic_id ?? "");
    const curPaperId = ed.draftPaperId ?? String(n.paper_id ?? "");
    const curPage = ed.draftPage ?? (n.page_num ?? "");
    const curTags = ed.draftTags ?? (n.tags || []).join(", ");
    const curMd = ed.draftMd ?? n.content_markdown ?? "";
    const isPreview = ed.tab === "preview";

    const topicOpts = state.topics
      .map((t) => `<option value="${t.id}" ${String(t.id) === curTopicId ? "selected" : ""}>${escapeHtml(t.name)}</option>`)
      .join("");
    const paperOpts = (state.allPapersCache || [])
      .map((p) => `<option value="${p.id}" ${String(p.id) === curPaperId ? "selected" : ""}>[P${p.id}] ${escapeHtml(p.title.slice(0, 60))}</option>`)
      .join("");

    detailPane.innerHTML = `
      <div class="note-detail-header">
        <strong>${ed.mode === "create" ? "新建个人笔记" : "编辑笔记"}</strong>
        <button class="text-link-btn" onclick="closeGlobalNoteDetail()">关闭</button>
      </div>
      <div class="note-detail-body">
        <div class="form-stack">
          <div class="form-field">
            <label for="globalNoteTitleInput">标题</label>
            <input id="globalNoteTitleInput" type="text" placeholder="例如：GRPO 的核心优化机制" value="${escapeHtml(curTitle)}" />
          </div>
          <div style="display:grid;grid-template-columns:1fr 1fr;gap:10px;">
            <div class="form-field">
              <label for="globalNoteTopicSelect">所属研究专题</label>
              <select id="globalNoteTopicSelect">
                <option value="">全局笔记</option>
                ${topicOpts}
              </select>
            </div>
            <div class="form-field">
              <label for="globalNoteTagsInput">标签（逗号分隔）</label>
              <input id="globalNoteTagsInput" type="text" placeholder="例如：优势估计, 阅读思考" value="${escapeHtml(curTags)}" />
            </div>
          </div>
          <div style="display:grid;grid-template-columns:1fr 100px;gap:10px;">
            <div class="form-field">
              <label for="globalNotePaperSelect">关联论文（可选）</label>
              <select id="globalNotePaperSelect">
                <option value="">不绑定单篇论文</option>
                ${paperOpts}
              </select>
            </div>
            <div class="form-field">
              <label for="globalNotePageInput">原文页码</label>
              <input id="globalNotePageInput" type="number" min="1" placeholder="页码" value="${escapeHtml(curPage)}" />
            </div>
          </div>
          <div class="form-field">
            <div class="md-editor-toolbar">
              <label for="globalNoteMdInput">Markdown 正文</label>
              <div class="mode-switch">
                <button type="button" class="mode-btn ${!isPreview ? "active" : ""}" onclick="switchGlobalNoteEditorTab('edit')">编辑</button>
                <button type="button" class="mode-btn ${isPreview ? "active" : ""}" onclick="switchGlobalNoteEditorTab('preview')">预览</button>
              </div>
            </div>
            ${
              isPreview
                ? `<div class="note-md-preview markdown-body">${renderMarkdown(curMd, true) || '<span class="field-hint">暂无内容</span>'}</div>`
                : `<textarea id="globalNoteMdInput" class="note-md-textarea" rows="12" placeholder="支持标题、列表、引用、代码块与表格…">${escapeHtml(curMd)}</textarea>`
            }
          </div>
          <div class="action-group" style="justify-content:flex-end;">
            <button type="button" class="btn" onclick="${ed.mode === "edit" ? `selectGlobalNote(${n.id})` : "closeGlobalNoteDetail()"}">取消</button>
            <button type="button" class="btn btn-primary" onclick="saveGlobalNoteForm(this)">保存笔记</button>
          </div>
        </div>
      </div>
    `;
    return;
  }

  const linkedPapersHtml =
    activeNote.linked_papers && activeNote.linked_papers.length
      ? `<div class="kv-block" style="margin-bottom:14px;">
          <span class="kv-label">关联论文</span>
          <div style="display:flex;flex-wrap:wrap;gap:6px;margin-top:4px;">
            ${activeNote.linked_papers
              .map(
                (lp) =>
                  `<button class="cite-jump-btn" onclick="jumpToEvidence(${lp.id}, ${activeNote.paper_id === lp.id && activeNote.page_num ? activeNote.page_num : 1}, ${jsArg(activeNote.selected_text || "")})">[P${lp.id}] ${escapeHtml(lp.title.slice(0, 42))}${activeNote.paper_id === lp.id && activeNote.page_num ? ` · 第 ${activeNote.page_num} 页` : ""}</button>`
              )
              .join("")}
          </div>
        </div>`
      : "";

  detailPane.innerHTML = `
    <div class="note-detail-header">
      <span class="tag">${escapeHtml(activeNote.source_label)} · ${escapeHtml(activeNote.topic_name)}</span>
      <div class="action-group">
        <button class="btn btn-sm" onclick="startEditGlobalNote(${activeNote.id})">编辑</button>
        <button class="btn btn-sm btn-danger-text" onclick="deleteGlobalNoteById(${activeNote.id}, this)">删除</button>
        <button class="text-link-btn" onclick="closeGlobalNoteDetail()">收起</button>
      </div>
    </div>
    <div class="note-detail-body">
      <h2 style="font-size:20px;margin-bottom:8px;">${escapeHtml(activeNote.title)}</h2>
      ${
        activeNote.tags.length
          ? `<div style="display:flex;gap:6px;flex-wrap:wrap;margin-bottom:12px;">${activeNote.tags.map((t) => `<span class="tag">${escapeHtml(t)}</span>`).join("")}</div>`
          : ""
      }
      ${linkedPapersHtml}
      <div class="panel-card">
        <div class="panel-card-body markdown-body">
          ${renderMarkdown(activeNote.content_markdown, true) || '<p class="field-hint">暂无正文</p>'}
        </div>
      </div>
      ${
        activeNote.citations && activeNote.citations.length
          ? `<h2>保留的原文引用</h2>${renderCitationCards(activeNote.citations)}`
          : ""
      }
    </div>
  `;
}

async function runNotesRAGQA() {
  if (state.notesQaPending) return;
  const question = readQuestion("notesQaInput");
  if (!question) return;
  const rawTopic = el("notesQaTopicSelect")?.value || "";
  const topic_id = rawTopic ? Number(rawTopic) : null;
  const include_paper_evidence = Boolean(el("notesQaIncludePapers")?.checked);

  const btn = el("notesQaSubmitBtn");
  const area = el("notesQaResultArea");
  state.notesQaPending = true;
  btn.disabled = true;
  area.innerHTML = resultNote("正在检索个人笔记与关联原文证据…");

  try {
    const res = await postJson("/api/notes/qa", {
      question,
      topic_id,
      include_paper_evidence,
    });
    const saveKey = registerSavableNotePayload({
      source_type: "qa",
      title: question,
      question,
      content_markdown: buildQaNoteMarkdown(question, res.answer_markdown || "", res.citations || []),
      topic_id,
      paper_ids: Array.from(new Set((res.citations || []).map((c) => c.paper_id).filter(Boolean))),
      citations: res.citations || [],
    });

    const html = `
      <div class="panel-card">
        <div class="panel-card-header">
          <h2>回答</h2>
          <button class="btn btn-sm" onclick="saveGeneratedResultAsNote('${saveKey}', this)">保存为笔记</button>
        </div>
        <div class="panel-card-body markdown-body">${renderMarkdown(res.answer_markdown, true)}</div>
      </div>
      <div class="verification-banner">
        <strong>检索与核验说明</strong>
        <p>${escapeHtml(res.verification?.message || "")}</p>
      </div>
      ${renderMatchedNotesCards(res.matched_notes)}
      ${res.citations && res.citations.length ? `<h2>关联论文原文出处</h2>${renderCitationCards(res.citations)}` : ""}
    `;
    state.notesQaResultHtml = html;
    area.innerHTML = html;
  } catch (err) {
    area.innerHTML = resultNote(`基于个人笔记问答失败：${err.message}`, true);
  } finally {
    state.notesQaPending = false;
    btn.disabled = false;
  }
}

// ==================== 问答历史回顾工作区 ====================

async function loadQaHistory() {
  const area = el("historyListArea");
  const rawTopic = el("historyTopicFilter")?.value || "";
  const q = rawTopic ? `?topic_id=${encodeURIComponent(rawTopic)}&limit=40` : "?limit=40";
  area.innerHTML = resultNote("正在加载问答历史…");

  const scopeLabels = {
    single: "单篇问答",
    selected: "多篇勾选问答",
    topic: "专题问答",
    notes: "个人笔记问答",
  };

  try {
    const items = await apiFetch(`/api/analysis/history${q}`);
    if (!items.length) {
      area.innerHTML = `<div class="blank-slate">
        <h2>暂无问答记录</h2>
        <p>在单篇阅读器、专题问答或基于个人笔记问答中发起的提问将自动保存在此。</p>
      </div>`;
      return;
    }

    area.innerHTML = items
      .map((item) => {
        const saveKey = registerSavableNotePayload({
          source_type: "qa",
          title: item.question,
          question: item.question,
          content_markdown: buildQaNoteMarkdown(item.question, item.answer_markdown || "", item.citations || []),
          topic_id: item.topic_id,
          paper_ids: item.paper_ids || [],
          citations: item.citations || [],
        });
        return `
          <article class="panel-card">
            <div class="panel-card-header">
              <div>
                <h2 style="font-size:15px;">${escapeHtml(item.question)}</h2>
                <div style="font-size:12px;color:var(--text-muted);margin-top:2px;">
                  ${escapeHtml(scopeLabels[item.scope_type] || item.scope_type)} · ${escapeHtml(item.topic_name)} · ${escapeHtml((item.created_at || "").replace("T", " ").slice(0, 19))}
                </div>
              </div>
              <button class="btn btn-sm" onclick="saveGeneratedResultAsNote('${saveKey}', this)">保存为笔记</button>
            </div>
            <div class="panel-card-body">
              <div class="markdown-body">${renderMarkdown(item.answer_markdown, true)}</div>
              ${
                item.citations && item.citations.length
                  ? `<details style="margin-top:10px;"><summary>查看关联原文出处 (${item.citations.length})</summary>${renderCitationCards(item.citations)}</details>`
                  : ""
              }
            </div>
          </article>
        `;
      })
      .join("");
  } catch (err) {
    area.innerHTML = resultNote(`无法加载问答历史：${err.message}`, true);
  }
}

async function initializeLibrary() {
  el("libraryStatus").textContent = "正在加载文献库…";
  try {
    await loadTopics();
  } catch (err) {
    el("libraryStatus").innerHTML = `${resultNote(`无法加载文献库：${err.message}`, true)}
      <button class="btn" onclick="initializeLibrary()">重试</button>`;
  }
}

window.addEventListener("DOMContentLoaded", () => {
  updateSelectedHint();
  initPdfSelectionInteractions();
  initializeLibrary();
  refreshApiSettings().catch((err) => {
    el("apiStatusText").textContent = "无法读取 API 状态";
    showToast(`无法读取 API 状态：${err.message}`);
  });
  document.addEventListener("selectionchange", () => {
    const button = el("usePageSelection");
    if (button) button.disabled = !readerSourceSelection();
  });
  el("selectionTranslateInput").addEventListener("input", () => {
    if (!state.reader) return;
    state.reader.translationPage = null;
    updateTranslationSourceHint();
  });
  el("singlePaperQaInput").addEventListener("input", () => {
    if (state.reader) state.reader.questionPage = null;
  });
  el("readerPageImg").addEventListener("error", () => {
    const image = el("readerPageImg");
    if (!image.hasAttribute("src") || el("pdfPageViewport").hidden) return;
    image.hidden = true;
    const notice = el("readerPageNotice");
    notice.textContent = "分页预览加载失败，可点击右上角「新窗口打开」查看原文件。";
    notice.hidden = false;
  });
  let resizeTimer = null;
  window.addEventListener("resize", () => {
    if (!state.reader || state.reader.mode === "native" || state.reader.zoom !== null) return;
    clearTimeout(resizeTimer);
    resizeTimer = setTimeout(() => renderReaderPage(false), 180);
  });
});
