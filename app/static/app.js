const USER_API_STORAGE_KEY = "zotero_research_user_api_cfg_v1";

const state = {
  topics: [],
  currentTopicId: null,
  papers: [],
  selectedPaperIds: new Set(),
  folder: { results: {}, paperCount: null },
  inspectorId: null,
  inspectorPaper: null,
  readers: new Map(),
  reader: null,
  readerRequest: 0,
  listRequest: 0,
  topicsRequest: 0,
  searchTimer: null,
  uploading: false,
  editingTopicMode: false,
  creatingParentId: null,
  movingPaperId: null,
  pollTimer: null,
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

// ==================== Zotero 式领域文件夹树管理 ====================

function buildFolderTreeHtml(parentId = null, depth = 0) {
  const children = state.topics.filter((t) => (t.parent_id ?? null) === parentId);
  return children
    .map((t) => {
      return `
        <button class="folder-row" style="--depth:${depth};" ${t.id === state.currentTopicId ? 'aria-current="true"' : ""}
                data-folder-id="${t.id}" onclick="selectTopic(${t.id})">
          <span class="folder-name" title="${escapeHtml(t.name)}">${escapeHtml(t.name)}</span>
          <span class="folder-count">${t.paper_count}<span class="sr-only"> 篇</span></span>
        </button>
        ${buildFolderTreeHtml(t.id, depth + 1)}
      `;
    })
    .join("");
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
  renderFolderNavigation();
  await loadPapers();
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
  el("emptyLibraryState").style.display = topic ? "none" : "flex";
  el("activeFolderStage").style.display = topic ? "flex" : "none";
  if (!topic) return;
  el("folderPath").textContent = topic.parent_id ? folderPath(topic.parent_id) : "文献库";
  el("currentFolderTitle").textContent = topic.name;
  el("currentFolderMeta").textContent = [
    `${topic.paper_count} 篇论文`, topic.research_focus, topic.description,
  ].filter(Boolean).join(" · ");
}

async function selectTopic(topicId) {
  if (state.currentTopicId === topicId) return;
  resetFolder(topicId);
  renderFolderNavigation();
  el("topicList").querySelector(`[data-folder-id="${topicId}"]`)?.focus();
  await loadPapers();
}

function resetFolder(topicId) {
  clearTimeout(state.searchTimer);
  clearTimeout(state.pollTimer);
  state.readerRequest++;
  state.currentTopicId = topicId;
  state.folder = { results: {}, paperCount: null };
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
  document.querySelectorAll(".folder-subview").forEach((panel) => panel.classList.toggle("active", panel.id === `fmode-${mode}`));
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
    el("paperInspectorBody").innerHTML = `
      <h2>${escapeHtml(p.title)}</h2>
      <button class="btn btn-primary" onclick="openPaperDetail(${p.id})">打开阅读</button>
      <div class="kv-block"><span class="kv-label">作者</span><span>${escapeHtml(p.authors || "未知")}</span></div>
      <div class="kv-block"><span class="kv-label">出版信息</span><span>${escapeHtml([p.year, p.venue, `${p.page_count} 页`].filter(Boolean).join(" · "))}</span></div>
      <div class="kv-block"><span class="kv-label">解析状态</span><div>${parseStatus(p)}</div>
        ${p.parse_error ? `<span class="error-text">${escapeHtml(p.parse_error)}</span>` : ""}</div>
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

// ==================== 单篇阅读工作区 ====================

function setCurrent(button, active, attribute) {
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

function activateLibraryTab(focus = true) {
  state.readerRequest++;
  saveReaderDrafts();
  state.reader = null;
  el("libraryShell").hidden = false;
  el("readerShell").classList.remove("active");
  el("pdfNativeFrame").removeAttribute("src");
  renderDocTabs();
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
        paper, page: 1, subTab: "summary", mode: paper.pages.length ? "page" : "native", quote: "", results: {},
        translationText: "", translationPage: null, question: "", questionPage: null,
      };
      state.readers.set(paperId, reader);
    }
    const changedReader = state.reader !== reader;
    saveReaderDrafts();
    if (targetPage != null) {
      reader.page = Math.min(Math.max(1, targetPage), Math.max(1, reader.paper.page_count));
      reader.mode = reader.paper.pages.some((page) => page.page_num === reader.page) ? "page" : "native";
      reader.quote = quote;
    }
    state.reader = reader;
    el("libraryShell").hidden = true;
    el("readerShell").classList.add("active");
    el("selectionTranslateInput").value = reader.translationText;
    updateTranslationSourceHint();
    el("singlePaperQaInput").value = reader.question;
    syncResult("translation");
    syncResult("singleQa");
    renderDocTabs();
    renderReaderHeading();
    switchReaderSubTab(reader.subTab);
    renderMainFigureAndStructuredOverview();
    if (changedReader) document.querySelectorAll(".study-body").forEach((panel) => { panel.scrollTop = 0; });
    renderReaderPage(true);
    el(targetPage != null ? "readerPageInput" : `readerTab${paperId}`).focus();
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
    renderReaderPage();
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
}

function setPdfViewMode(mode) {
  state.reader.mode = mode;
  renderReaderPage(true);
}

function renderReaderPage(scrollToTop = false) {
  const { paper, page, mode, quote } = state.reader;
  const pdfUrl = `/api/papers/${paper.id}/pdf`;
  const pageObj = paper.pages.find((entry) => entry.page_num === page);
  const native = mode === "native";
  const frame = el("pdfNativeFrame");
  const image = el("readerPageImg");
  const notice = el("readerPageNotice");
  setCurrent(el("pdfModePageBtn"), !native, "aria-pressed");
  setCurrent(el("pdfModeNativeBtn"), native, "aria-pressed");
  el("readerPageInput").value = page;
  el("readerPageInput").max = Math.max(1, paper.page_count);
  el("readerTotalPages").textContent = paper.page_count;
  el("readerPrevPage").disabled = page <= 1;
  el("readerNextPage").disabled = page >= paper.page_count;
  el("readerDownloadPdfLink").href = `${pdfUrl}#page=${page}`;
  el("readerQuoteBar").hidden = !quote;
  el("readerQuoteBar").textContent = quote ? `第 ${page} 页原文摘录：${quote}` : "";
  el("pdfPageViewport").hidden = native;
  frame.hidden = !native;
  if (native) {
    const url = `${pdfUrl}#page=${page}&toolbar=0`;
    if (frame.getAttribute("src") !== url) frame.src = url;
  }
  if (!native && pageObj) {
    const url = `${pageObj.image_url}?t=${encodeURIComponent(paper.updated_at)}`;
    const changed = image.getAttribute("src") !== url;
    if (changed) {
      image.hidden = false;
      notice.hidden = true;
      image.src = url;
    }
    image.alt = `论文第 ${page} 页`;
  } else {
    image.hidden = true;
    image.removeAttribute("src");
    notice.hidden = native;
    notice.textContent = `第 ${page} 页暂无分页预览。请切换到「原始 PDF」继续阅读。`;
  }
  if (scrollToTop) el("pdfPageViewport").scrollTop = 0;
  renderPageLayoutPane(pageObj);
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
        </div>`
        )
        .join("")
    : `<div style="font-size:12.5px;color:#64748b;">本页未检测到独立图表。</div>`;

  const formulaHtml = (pageObj.formulas || []).length
    ? pageObj.formulas
        .map(
          (fm) => `
        <div class="semantic-item">
          <code style="font-size:12.5px;display:block;margin-bottom:4px;">${escapeHtml(fm.latex)}</code>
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
  state.reader.translationPage = state.reader.page;
  el("selectionTranslateInput").value = text;
  updateTranslationSourceHint();
  el("selectionTranslateInput").focus();
}

function updateTranslationSourceHint() {
  const page = state.reader.translationPage;
  el("translationSourceHint").hidden = page === null;
  el("translationSourceHint").textContent = page === null ? "" : `选自本篇第 ${page} 页`;
}

function runSelectionTranslation() {
  const text = el("selectionTranslateInput").value.trim();
  if (!text) {
    showToast("请先选取或粘贴要翻译的文字");
    el("selectionTranslateInput").focus();
    return;
  }
  const reader = state.reader;
  return runResult("translation", "/api/reading/translate", {
    text, paper_id: reader.paper.id, page_num: reader.translationPage,
  }, (res) => {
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
  }, `原文：${text.length > 120 ? `${text.slice(0, 120)}…` : text}`);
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

// ==================== 分析请求与原文出处 ====================

function renderMarkdown(text, linkCitations = false) {
  const inline = (value) => {
    const tokens = /(`[^`\n]+`|\*\*[^*\n]+\*\*|\[P\d+-p\.?\d+\])/g;
    return value.split(tokens).map((token, index) => {
      if (index % 2 === 0) return escapeHtml(token);
      const match = token.replace(/^`|`$/g, "").match(/^\[P(\d+)-p\.?(\d+)\]$/);
      if (match && linkCitations) {
        return `<button class="cite-jump-btn" onclick="jumpToEvidence(${Number(match[1])}, ${Number(match[2])})">第 ${Number(match[2])} 页</button>`;
      }
      if (token.startsWith("`")) return `<code>${escapeHtml(token.slice(1, -1))}</code>`;
      if (token.startsWith("**")) return `<strong>${inline(token.slice(2, -2))}</strong>`;
      return escapeHtml(token);
    }).join("");
  };
  return String(text ?? "").trim().split(/\r?\n\s*\r?\n/).filter(Boolean).map((block) => {
    const lines = block.split(/\r?\n/);
    let html = "";
    let list = "";
    for (const line of lines) {
      const heading = line.match(/^#{1,6}\s+(.+)$/);
      const item = line.match(/^\s*([-*]|\d+\.)\s+(.+)$/);
      const quote = line.match(/^>\s*(.+)$/);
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
  }).join("");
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

const resultPanels = {
  translation: { area: "selectionTranslateResult", button: "runTransBtn", label: "翻译", reader: true },
  singleQa: { area: "singlePaperQaResult", button: "singlePaperQaBtn", label: "问答", reader: true },
  folderQa: {
    area: "folderQaResultArea", button: "folderQaBtn", label: "问答", scope: "folderQaScopeSelect",
    hint: "folderQaScopeHint", minimum: 1, intro: "从当前文件夹的论文中查找答案，并查看引用页码。",
  },
  compare: {
    area: "compareResultArea", button: "compareSubmitBtn", label: "对比", scope: "compareScopeSelect",
    hint: "compareScopeHint", minimum: 2, intro: "比较论文的方法、数据集、指标与实验条件。",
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
      : `${selected ? "已勾选" : "当前文件夹共"} ${count} 篇${count < panel.minimum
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
    : panel.intro ? `<div class="blank-slate"><h2>${kind === "compare" ? "跨论文对比" : "文件夹问答"}</h2><p>${panel.intro}</p></div>` : "";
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
      : `当前文件夹全部论文（${count} 篇）`,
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
  return runResult("folderQa", "/api/analysis/qa", { ...scope.payload, question }, renderQaResult, `${scope.label}\n问题：${question}`);
}

function runSinglePaperQA() {
  const question = readQuestion("singlePaperQaInput");
  if (!question) return;
  const { paper, questionPage } = state.reader;
  return runResult("singleQa", "/api/analysis/qa", {
    topic_id: paper.folder_id, scope_type: "single", paper_ids: [paper.id], focus_page: questionPage, question,
  }, renderQaResult, `问题：${question}`);
}

function renderCoverage(res) {
  const skipped = res.coverage.skipped_papers || [];
  return `<div class="verification-banner ${escapeHtml(res.verification.overall_level)}">
    <strong>原文核验</strong>
    <p>已纳入 ${res.coverage.covered_count}/${res.coverage.requested_count} 篇论文。${escapeHtml(res.verification.message)}</p>
    ${skipped.length ? `<p>未纳入：${skipped.map((p) => escapeHtml(p.title)).join("、")}</p>` : ""}
  </div>`;
}

function renderQaResult(res) {
  const trace = res.agent_trace || {};
  const tools = (trace.tool_calls || []).map((item) => escapeHtml(item.tool)).join("、");
  return `
    <div class="panel-card">
      <div class="panel-card-header"><h2>回答</h2></div>
      <div class="panel-card-body markdown-body">${renderMarkdown(res.answer_markdown, true)}</div>
    </div>
    ${renderCoverage(res)}
    <h2>原文出处</h2>
    ${renderCitationCards(res.citations)}
    ${trace.prompt_used ? `<details class="trace"><summary>查看处理过程</summary>
      <p>提示词：${escapeHtml(trace.prompt_used)}；工具：${tools || "无"}。</p></details>` : ""}
  `;
}

function runCrossComparison() {
  const scope = folderAnalysisScope("compare");
  if (!scope) return;
  const focus = el("compareFocusInput").value.trim();
  const payload = focus ? { ...scope.payload, focus_aspect: focus } : scope.payload;
  return runResult("compare", "/api/analysis/compare", payload, renderComparison, focus ? `${scope.label}\n对比重点：${focus}` : scope.label);
}

function renderComparison(res) {
    const comp = res.experimental_comparability || {};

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
    state.reader.translationPage = null;
    updateTranslationSourceHint();
  });
  el("singlePaperQaInput").addEventListener("input", () => { state.reader.questionPage = null; });
  el("readerPageImg").addEventListener("error", () => {
    const image = el("readerPageImg");
    if (!image.hasAttribute("src") || el("pdfPageViewport").hidden) return;
    image.hidden = true;
    const notice = el("readerPageNotice");
    notice.textContent = "分页预览加载失败。可切换到「原始 PDF」继续阅读。";
    notice.hidden = false;
  });
});
