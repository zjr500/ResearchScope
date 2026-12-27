// ==================== 专题论文亲疏关系图谱（vis-network · 四视角 · 双态抽屉 · 上下联动） ====================

const AFFINITY_CATEGORIES = {
  evolution: { label: "演进与继承", color: "#2563eb" },
  comparison: { label: "平行与对比", color: "#16a34a" },
  complement: { label: "互补与融合", color: "#9333ea" },
  association: { label: "关联与背景", color: "#ea580c" },
};

const AFFINITY_STANDARD_LABELS = [
  { category: "evolution", label: "痛点改进", is_directed: true, verb: "痛点改进了" },
  { category: "evolution", label: "继承拓展", is_directed: true, verb: "继承拓展了" },
  { category: "evolution", label: "基础依赖", is_directed: true, verb: "基础依赖于" },
  { category: "comparison", label: "同题竞争", is_directed: false, verb: "同题竞争" },
  { category: "comparison", label: "质疑/反驳", is_directed: true, verb: "质疑/反驳了" },
  { category: "complement", label: "方法互补", is_directed: false, verb: "方法互补" },
  { category: "association", label: "背景引用", is_directed: true, verb: "背景引用了" },
  { category: "association", label: "共用基准", is_directed: false, verb: "共用基准" },
  { category: "association", label: "综述涵盖", is_directed: true, verb: "综述涵盖了" },
];

const affinityState = {
  topicId: null,
  data: null,
  viewMode: "all", // 'all' | 'citation' | 'method' | 'dataset'
  minStrength: 0.35,
  selected: null, // null | { kind: 'node'|'edge', id: number }
  network: null,
  nodesDS: null,
  edgesDS: null,
};

function _affinityNodeMap() {
  const map = new Map();
  for (const n of affinityState.data?.nodes || []) map.set(n.id, n);
  return map;
}

function _affinityVerbForLabel(label) {
  const hit = AFFINITY_STANDARD_LABELS.find((x) => x.label === label);
  return hit ? hit.verb : `${label}了`;
}

function _filterAffinityEdges(edges, viewMode, minStrength) {
  return (edges || []).filter((e) => {
    const bd = e.breakdown || {};
    if (e.strength < minStrength && !(viewMode === "citation" && bd.citation_hit)) {
      return false;
    }
    if (viewMode === "citation") return Boolean(bd.citation_hit);
    if (viewMode === "method") return ["evolution", "comparison", "complement"].includes(e.relation_category);
    if (viewMode === "dataset") return (bd.shared_datasets || []).length > 0;
    return true;
  });
}

function switchAffinityView(viewMode) {
  affinityState.viewMode = viewMode;
  document.querySelectorAll("[data-gview]").forEach((btn) => {
    setCurrent(btn, btn.dataset.gview === viewMode, "aria-pressed");
  });
  renderAffinityGraph();
  renderAffinityDrawer();
}

function onAffinityThresholdChange(val) {
  const num = Math.max(0, Math.min(0.95, Number(val) || 0));
  affinityState.minStrength = num;
  const labelEl = el("affinityThresholdVal");
  if (labelEl) labelEl.textContent = num.toFixed(2);
  renderAffinityGraph();
  renderAffinityDrawer();
}

async function loadAffinityGraph() {
  if (!state.currentTopicId) return;
  const canvas = el("affinityGraphCanvas");
  if (!canvas) return;

  const prevSelected = affinityState.topicId === state.currentTopicId ? affinityState.selected : null;
  affinityState.topicId = state.currentTopicId;
  affinityState.selected = prevSelected;
  _destroyAffinityNetwork();
  canvas.innerHTML = `<div class="blank-slate">正在加载专题论文亲疏关系图谱…</div>`;

  try {
    const data = await apiFetch(`/api/topics/${state.currentTopicId}/graph`);
    affinityState.data = data;
    renderAffinityGraph();
    renderAffinityDrawer();
  } catch (err) {
    canvas.innerHTML = resultNote(`加载关系图谱失败：${err.message}`, true);
  }
}

async function rebuildCurrentAffinityGraph() {
  if (!state.currentTopicId) return;
  const data = await apiFetch(`/api/topics/${state.currentTopicId}/graph/rebuild`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      use_llm: true,
      min_strength: affinityState.minStrength,
    }),
  });
  affinityState.topicId = state.currentTopicId;
  affinityState.data = data;
  affinityState.selected = null;
  renderAffinityGraph();
  renderAffinityDrawer();
  showToast("论文亲疏关系图谱已重新计算（人工修正边已保留）");
}

function _destroyAffinityNetwork() {
  if (affinityState.network) {
    try {
      affinityState.network.destroy();
    } catch (_) {}
    affinityState.network = null;
  }
  affinityState.nodesDS = null;
  affinityState.edgesDS = null;
}

function renderAffinityGraph() {
  const canvas = el("affinityGraphCanvas");
  const metaBar = el("graphMetaBar");
  if (!canvas || !metaBar) return;

  const data = affinityState.data;
  if (!data || !data.nodes || data.nodes.length === 0) {
    _destroyAffinityNetwork();
    canvas.innerHTML = `<div class="blank-slate">当前专题尚无已完成解析的论文，请先上传并解析至少 2 篇 PDF。</div>`;
    metaBar.textContent = "0 篇已解析论文";
    return;
  }

  const visibleEdges = _filterAffinityEdges(data.edges || [], affinityState.viewMode, affinityState.minStrength);
  const highlightNodeIds = new Set();
  if (affinityState.viewMode === "dataset") {
    for (const e of visibleEdges) {
      highlightNodeIds.add(e.source_paper_id);
      highlightNodeIds.add(e.target_paper_id);
    }
  }

  // 若选中的边在当前视角下被过滤掉，清除选中态
  if (affinityState.selected?.kind === "edge" && !visibleEdges.some((e) => e.id === affinityState.selected.id)) {
    affinityState.selected = null;
  }

  const stats = data.stats || {};
  const viewNames = {
    all: "综合亲疏总图",
    citation: "仅看引用网络",
    method: "仅看方法脉络",
    dataset: "共用数据集高亮",
  };
  const manualHint = stats.manual_edge_count ? ` · 人工锁定 ${stats.manual_edge_count} 条` : "";
  const skippedHint = stats.skipped_paper_count ? ` · 跳过未解析 ${stats.skipped_paper_count} 篇` : "";
  metaBar.innerHTML = `
    <span>${escapeHtml(viewNames[affinityState.viewMode] || "综合亲疏总图")} · 显示 <strong>${data.nodes.length}</strong> 篇论文 / <strong>${visibleEdges.length}</strong> 条边（总计 ${stats.edge_count || 0} 条${manualHint}${skippedHint}）</span>
    <span>可拖拽调整布局 · 滚轮缩放 · 点击节点或连线查看详情</span>
  `;

  if (typeof window.vis === "undefined" || !window.vis.Network) {
    canvas.innerHTML = resultNote("vis-network 绘图库未加载，请刷新页面重试。", true);
    return;
  }

  _destroyAffinityNetwork();
  canvas.innerHTML = "";

  const visNodes = data.nodes.map((n) => {
    const isDimmed = affinityState.viewMode === "dataset" && highlightNodeIds.size > 0 && !highlightNodeIds.has(n.id);
    const cent = Number(n.centrality || 0);
    const isHub = n.role_label === "核心枢纽";
    const pal = n.cluster_palette || { node_bg: "#eff6ff", node_border: "#2563eb", text: "#1e293b" };
    const yearStr = n.year ? `\n(${n.year})` : "";
    const hubPrefix = isHub ? "★ " : "";
    const roleTag = isHub ? " · 核心" : "";
    return {
      id: n.id,
      label: `${hubPrefix}${n.short_label}${roleTag}${yearStr}`,
      title: `${n.title}${n.year ? ` (${n.year})` : ""}\n角色：${n.role_label || "论文"} · 所属：${n.cluster_name || "独立分支"}`,
      shape: "box",
      margin: Math.round(9 + cent * 7),
      borderWidth: isHub ? 3 : 2,
      borderWidthSelected: 3.5,
      shadow: isHub ? { enabled: true, color: "rgba(37,99,235,0.22)", size: 10, x: 0, y: 3 } : false,
      color: isDimmed
        ? { background: "#f1f5f9", border: "#cbd5e1", highlight: { background: "#e2e8f0", border: "#64748b" } }
        : {
            background: pal.node_bg,
            border: pal.node_border,
            highlight: { background: "#dbeafe", border: "#1d4ed8" },
            hover: { background: "#dbeafe", border: "#1d4ed8" },
          },
      font: {
        color: isDimmed ? "#94a3b8" : "#1e293b",
        size: Math.round(12 + cent * 3.5),
        face: "system-ui, -apple-system, sans-serif",
        multi: false,
      },
      shapeProperties: { borderRadius: 11 },
    };
  });

  const visEdges = visibleEdges.map((e) => {
    const catMeta = AFFINITY_CATEGORIES[e.relation_category] || AFFINITY_CATEGORIES.association;
    const isWeak = e.strength < 0.45;
    const manualMark = e.is_manual ? " ★" : "";
    return {
      id: e.id,
      from: e.source_paper_id,
      to: e.target_paper_id,
      label: `${e.strength.toFixed(2)} ${e.relation_label}${manualMark}`,
      length: Math.round(280 - 185 * e.strength),
      width: Number((1.1 + 4.2 * e.strength).toFixed(1)),
      arrows: e.is_directed ? { to: { enabled: true, scaleFactor: 0.78 } } : "",
      dashes: isWeak ? [6, 5] : false,
      color: {
        color: catMeta.color,
        highlight: "#0f172a",
        hover: catMeta.color,
        opacity: isWeak ? 0.65 : 0.92,
      },
      font: {
        size: 11,
        color: "#334155",
        strokeWidth: 3,
        strokeColor: "#f8fafc",
        align: "top",
      },
      smooth: { type: "dynamic" },
    };
  });

  affinityState.nodesDS = new window.vis.DataSet(visNodes);
  affinityState.edgesDS = new window.vis.DataSet(visEdges);

  const options = {
    width: "100%",
    height: "440px",
    autoResize: true,
    interaction: {
      hover: true,
      tooltipDelay: 200,
      dragNodes: true,
      dragView: true,
      zoomView: true,
    },
    physics: {
      enabled: true,
      solver: "forceAtlas2Based",
      forceAtlas2Based: {
        gravitationalConstant: -55,
        centralGravity: 0.012,
        springConstant: 0.06,
        damping: 0.55,
        avoidOverlap: 0.85,
      },
      stabilization: {
        enabled: true,
        iterations: 160,
        updateInterval: 25,
        fit: true,
      },
    },
  };

  const net = new window.vis.Network(
    canvas,
    { nodes: affinityState.nodesDS, edges: affinityState.edgesDS },
    options
  );
  affinityState.network = net;

  // 在底层画布实时绘制淡色圆角虚线「流派聚类圈框」，拖拽节点时自动动态跟随
  const clusters = data.clusters || [];
  if (clusters.length > 0) {
    net.on("beforeDrawing", (ctx) => {
      for (const cl of clusters) {
        const pids = cl.paper_ids || [];
        if (pids.length < 2) continue;
        let minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity;
        let valid = 0;
        for (const pid of pids) {
          try {
            const box = net.getBoundingBox(pid);
            if (!box || !Number.isFinite(box.left)) continue;
            minX = Math.min(minX, box.left);
            minY = Math.min(minY, box.top);
            maxX = Math.max(maxX, box.right);
            maxY = Math.max(maxY, box.bottom);
            valid++;
          } catch (_) {}
        }
        if (valid < 2) continue;

        const padX = 28, padTop = 34, padBottom = 22, r = 16;
        const x = minX - padX, y = minY - padTop;
        const w = maxX - minX + padX * 2, h = maxY - minY + padTop + padBottom;
        const pal = cl.palette || { fill: "rgba(37,99,235,0.06)", stroke: "#93c5fd", text: "#1d4ed8" };

        ctx.save();
        ctx.beginPath();
        ctx.moveTo(x + r, y);
        ctx.lineTo(x + w - r, y);
        ctx.quadraticCurveTo(x + w, y, x + w, y + r);
        ctx.lineTo(x + w, y + h - r);
        ctx.quadraticCurveTo(x + w, y + h, x + w - r, y + h);
        ctx.lineTo(x + r, y + h);
        ctx.quadraticCurveTo(x, y + h, x, y + h - r);
        ctx.lineTo(x, y + r);
        ctx.quadraticCurveTo(x, y, x + r, y);
        ctx.closePath();

        ctx.fillStyle = pal.fill;
        ctx.fill();
        ctx.setLineDash([6, 5]);
        ctx.lineWidth = 1.6;
        ctx.strokeStyle = pal.stroke;
        ctx.stroke();

        ctx.setLineDash([]);
        ctx.font = "600 12px system-ui, -apple-system, sans-serif";
        ctx.fillStyle = pal.text;
        const labelText = `${cl.name}（平均亲疏 ${Number(cl.avg_strength || 0).toFixed(2)}）`;
        ctx.fillText(labelText, x + 12, y + 19);
        ctx.restore();
      }
    });
  }

  // 收敛后冻结物理引擎，防止持续抖动影响点选，同时保留手动微调拖拽
  net.once("stabilizationIterationsDone", () => {
    net.setOptions({ physics: false });
    net.fit({ animation: { duration: 220, easingFunction: "easeInOutQuad" } });
  });

  net.on("click", (params) => {
    if (params.nodes && params.nodes.length > 0) {
      affinityState.selected = { kind: "node", id: Number(params.nodes[0]) };
      renderAffinityDrawer();
    } else if (params.edges && params.edges.length > 0) {
      affinityState.selected = { kind: "edge", id: Number(params.edges[0]) };
      renderAffinityDrawer();
    } else {
      affinityState.selected = null;
      renderAffinityDrawer();
    }
  });

  if (affinityState.selected?.kind === "node") {
    try {
      net.selectNodes([affinityState.selected.id]);
    } catch (_) {}
  } else if (affinityState.selected?.kind === "edge") {
    try {
      net.selectEdges([affinityState.selected.id]);
    } catch (_) {}
  }
}

function selectAffinityItem(kind, id) {
  affinityState.selected = { kind, id: Number(id) };
  if (affinityState.network) {
    try {
      if (kind === "node") affinityState.network.selectNodes([Number(id)]);
      if (kind === "edge") affinityState.network.selectEdges([Number(id)]);
    } catch (_) {}
  }
  renderAffinityDrawer();
}

function renderAffinityDrawer() {
  const titleEl = el("graphDetailTitle");
  const bodyEl = el("graphDetailBody");
  if (!titleEl || !bodyEl) return;

  const data = affinityState.data;
  if (!data || !affinityState.selected) {
    titleEl.textContent = "节点 / 连线详情抽屉";
    bodyEl.innerHTML = `<p class="field-hint">点击左侧图中的任意<strong>论文节点</strong>或<strong>关系连线</strong>，查看核心主图、Top 亲近邻居、四维亲疏打分与核验证据，并可一键联动下方 9 字段深度对比。</p>`;
    return;
  }

  const nodeMap = _affinityNodeMap();
  const allEdges = data.edges || [];

  // ==================== 交互态 A：点击节点 ====================
  if (affinityState.selected.kind === "node") {
    const node = nodeMap.get(affinityState.selected.id);
    if (!node) {
      affinityState.selected = null;
      renderAffinityDrawer();
      return;
    }
    titleEl.textContent = "节点详情抽屉";

    const neighbors = allEdges
      .filter((e) => e.source_paper_id === node.id || e.target_paper_id === node.id)
      .map((e) => {
        const isSource = e.source_paper_id === node.id;
        const otherId = isSource ? e.target_paper_id : e.source_paper_id;
        const other = nodeMap.get(otherId);
        let dirDesc = `${e.relation_label}（无向）`;
        if (e.is_directed) {
          const verb = _affinityVerbForLabel(e.relation_label);
          dirDesc = isSource ? `本篇${verb}它` : `它${verb}本篇`;
        }
        return { edge: e, other, dirDesc };
      })
      .filter((x) => x.other)
      .sort((a, b) => b.edge.strength - a.edge.strength);

    const figBlock =
      node.has_main_figure && node.main_figure_url
        ? `<div style="margin:8px 0;">
            <img class="drawer-fig-thumb" src="${escapeHtml(node.main_figure_url)}" alt="核心主图"
              onclick="openImageLightbox(${jsArg(node.main_figure_url)}, ${jsArg(node.title + " - 核心主图")})" />
            <div style="font-size:11.5px;color:#64748b;margin-top:3px;">${escapeHtml(node.main_figure_label || "核心主图")}${node.main_figure_page ? ` · 第 ${node.main_figure_page} 页` : ""}（点击放大）</div>
          </div>`
        : `<div class="field-hint" style="margin:6px 0;">该论文尚未提取核心主图</div>`;

    const neighborHtml = neighbors.length
      ? neighbors
          .slice(0, 6)
          .map(
            (nb, idx) => `
          <button class="neighbor-item" onclick="selectAffinityItem('edge', ${nb.edge.id})">
            <span style="min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">
              <strong>${idx + 1}.</strong> ${escapeHtml(nb.other.short_label)}
            </span>
            <span style="flex-shrink:0;color:#1d4ed8;font-weight:600;">${nb.edge.strength.toFixed(2)} · ${escapeHtml(nb.dirDesc)}</span>
          </button>`
          )
          .join("")
      : `<p class="field-hint">当前专题下暂无与本篇相连的亲疏关系边。</p>`;

    bodyEl.innerHTML = `
      <div class="drawer-badge-row">
        <span class="drawer-pill ${node.role_label === "核心枢纽" ? "manual" : ""}">${node.role_label === "核心枢纽" ? "★ " : ""}${escapeHtml(node.role_label || "论文")}</span>
        ${node.year ? `<span class="drawer-pill">${escapeHtml(node.year)}</span>` : ""}
        ${node.venue ? `<span class="drawer-pill muted">${escapeHtml(node.venue)}</span>` : ""}
        <span class="drawer-pill muted">${escapeHtml(parseLabels[node.parse_status] || node.parse_status)}${node.page_count ? ` · ${node.page_count} 页` : ""}</span>
      </div>
      <div style="font-weight:700;font-size:13.5px;line-height:1.45;margin-bottom:4px;">${escapeHtml(node.title)}</div>
      <div style="font-size:12px;color:#64748b;margin-bottom:6px;">
        简称：${escapeHtml(node.short_label)} · 所属：${escapeHtml(node.cluster_name || "独立分支")} · 中心度：${Number(node.centrality || 0).toFixed(2)}
      </div>
      ${figBlock}
      <div style="font-size:12px;font-weight:700;margin-top:10px;">同专题 Top 亲近邻居（按亲疏度排序）</div>
      <div class="neighbor-list">${neighborHtml}</div>
      <div class="drawer-actions">
        <button class="btn btn-sm" onclick="openPaperDetail(${node.id})">打开阅读器</button>
        ${node.has_main_figure && node.main_figure_url ? `<button class="btn btn-sm" onclick="openImageLightbox(${jsArg(node.main_figure_url)}, ${jsArg(node.title + " - 核心主图")})">放大核心主图</button>` : ""}
        <button class="btn btn-sm btn-primary" onclick="addPaperToCompareQueue(${node.id})">+ 加入下方对比</button>
      </div>
    `;
    return;
  }

  // ==================== 交互态 B：点击连线 ====================
  const edge = allEdges.find((e) => e.id === affinityState.selected.id);
  if (!edge) {
    affinityState.selected = null;
    renderAffinityDrawer();
    return;
  }
  titleEl.textContent = "连线详情抽屉";

  const src = nodeMap.get(edge.source_paper_id);
  const tgt = nodeMap.get(edge.target_paper_id);
  const catMeta = AFFINITY_CATEGORIES[edge.relation_category] || AFFINITY_CATEGORIES.association;
  const bd = edge.breakdown || {};
  const srcLabel = src ? src.short_label : `论文 ${edge.source_paper_id}`;
  const tgtLabel = tgt ? tgt.short_label : `论文 ${edge.target_paper_id}`;
  const dirSentence = edge.is_directed
    ? `方向明确：${srcLabel} ${_affinityVerbForLabel(edge.relation_label)} ${tgtLabel}（有向）`
    : `对称关系：${srcLabel} 与 ${tgtLabel} 互为「${edge.relation_label}」（无向）`;

  const sharedDsText = (bd.shared_datasets || []).length
    ? `命中：${bd.shared_datasets.join("、")}`
    : "未检测到共用数据集";

  // 决定引用跳转的目标论文（若 target_cites_source 则跳 target，否则跳 source）
  const evidencePaperId =
    bd.citation_dir === "target_cites_source" ? edge.target_paper_id : edge.source_paper_id;
  const citeText = bd.citation_hit
    ? `命中引用${edge.evidence_page ? ` · 第 ${edge.evidence_page} 页` : ""}`
    : "未检测到直接引用";

  const barRow = (label, val, extra = "") => {
    const pct = Math.round(Math.max(0, Math.min(1, Number(val) || 0)) * 100);
    return `
      <div class="breakdown-item">
        <div class="breakdown-item-head">
          <span>${escapeHtml(label)}${extra ? ` <span style="color:#64748b;">(${escapeHtml(extra)})</span>` : ""}</span>
          <strong>${Number(val || 0).toFixed(2)}</strong>
        </div>
        <div class="breakdown-bar"><i style="width:${pct}%;background:${catMeta.color};"></i></div>
      </div>`;
  };

  const persp = edge.perspective || {};
  const secLabels = persp.secondary_labels || [];
  const secPillsHtml = secLabels
    .map((lb) => `<span class="drawer-pill muted">+ ${escapeHtml(lb)}</span>`)
    .join("");

  const hasPerspective = Boolean(persp.common_ground || persp.key_difference || persp.evolution_note);
  const perspectiveHtml = hasPerspective
    ? `
      <div class="perspective-box">
        ${persp.common_ground ? `<div class="perspective-row"><span class="perspective-tag p-common">共同点</span><span>${escapeHtml(persp.common_ground)}</span></div>` : ""}
        ${persp.key_difference ? `<div class="perspective-row"><span class="perspective-tag p-diff">核心分歧</span><span>${escapeHtml(persp.key_difference)}</span></div>` : ""}
        ${persp.evolution_note ? `<div class="perspective-row"><span class="perspective-tag p-evo">演进承接</span><span>${escapeHtml(persp.evolution_note)}</span></div>` : ""}
      </div>`
    : "";

  titleEl.textContent = "双篇关系透视卡";
  bodyEl.innerHTML = `
    <div class="drawer-badge-row">
      <span class="drawer-pill" style="background:${catMeta.color}18;color:${catMeta.color};">${escapeHtml(catMeta.label)} · ${escapeHtml(edge.relation_label)}</span>
      <span class="drawer-pill muted">${edge.is_directed ? "有向" : "无向"}</span>
      <span class="drawer-pill ${edge.is_manual ? "manual" : "muted"}">${edge.is_manual ? "★ 人工锁定" : "自动生成"}</span>
      ${secPillsHtml}
    </div>
    <div style="font-weight:700;font-size:13px;line-height:1.4;">${escapeHtml(srcLabel)} ${edge.is_directed ? "→" : "—"} ${escapeHtml(tgtLabel)}</div>
    <div style="font-size:12px;color:#475569;margin-top:4px;">${escapeHtml(dirSentence)}</div>

    ${perspectiveHtml}

    <div class="drawer-strength-box">
      <span style="font-size:12.5px;font-weight:600;">综合亲疏度</span>
      <span class="drawer-strength-num" style="color:${catMeta.color};">${edge.strength.toFixed(2)}</span>
    </div>

    <div style="font-size:12px;font-weight:700;margin-top:6px;">亲疏度分项与核验依据</div>
    <div class="breakdown-list">
      ${barRow("方法/架构相似度", bd.method_sim, "语义主分 55%")}
      ${barRow("研究问题相似度", bd.problem_sim, "语义主分 45%")}
      ${barRow("共用数据集重合", bd.dataset_overlap, sharedDsText + ((bd.shared_datasets || []).length ? " · 显式加分" : ""))}
      ${barRow("文献引用扫描", bd.citation_hit ? 1 : 0, citeText + (bd.citation_hit ? " · 加分 +0.15" : ""))}
    </div>

    ${
      edge.rationale
        ? `<div style="font-size:12px;font-weight:700;margin-top:8px;">综合关系说明</div>
           <div style="font-size:12.5px;line-height:1.5;color:#1e293b;background:#fff;border:1px solid var(--border);border-radius:6px;padding:8px 10px;margin-top:4px;">
             ${escapeHtml(edge.rationale)}
           </div>`
        : ""
    }

    ${
      edge.evidence_snippet
        ? `<div style="font-size:11.5px;color:#64748b;margin-top:6px;line-height:1.45;border-left:3px solid #cbd5e1;padding-left:8px;">
            原文摘录：${escapeHtml(edge.evidence_snippet)}
          </div>`
        : ""
    }

    <div class="drawer-actions">
      ${
        edge.evidence_page
          ? `<button class="btn btn-sm" onclick="jumpToEvidence(${evidencePaperId}, ${edge.evidence_page}, ${jsArg(edge.evidence_snippet || "")})">跳原文 (p.${edge.evidence_page})</button>`
          : ""
      }
      <button class="btn btn-sm" onclick="openAffinityRelationForm(${edge.id})">修正/自定义标签</button>
      <button class="btn btn-sm btn-danger-text" onclick="deleteAffinityRelation(${edge.id})">删除</button>
      <button class="btn btn-sm btn-primary" onclick="comparePaperPair(${edge.source_paper_id}, ${edge.target_paper_id})">对比这两篇</button>
    </div>
  `;
}

// ==================== 人工新增 / 修正关系表单 ====================

function openAffinityRelationForm(editEdgeId = null) {
  const titleEl = el("graphDetailTitle");
  const bodyEl = el("graphDetailBody");
  const nodes = affinityState.data?.nodes || [];
  if (!titleEl || !bodyEl) return;
  if (nodes.length < 2) {
    showToast("至少需要 2 篇已解析论文才能添加关系");
    return;
  }

  const editing = editEdgeId
    ? (affinityState.data?.edges || []).find((e) => e.id === Number(editEdgeId))
    : null;
  titleEl.textContent = editing ? "修正论文关系（保存后人工锁定）" : "手动新增论文关系";

  const srcDefault = editing ? editing.source_paper_id : nodes[0].id;
  const tgtDefault = editing ? editing.target_paper_id : nodes[1].id;
  const catDefault = editing ? editing.relation_category : "evolution";
  const labelDefault = editing ? editing.relation_label : "痛点改进";
  const dirDefault = editing ? Boolean(editing.is_directed) : true;
  const strengthDefault = editing ? editing.strength : 0.8;

  const paperOptions = (selectedId) =>
    nodes
      .map(
        (n) =>
          `<option value="${n.id}" ${n.id === selectedId ? "selected" : ""}>${escapeHtml(n.short_label)}</option>`
      )
      .join("");

  const presetOptions = AFFINITY_STANDARD_LABELS.map(
    (item) =>
      `<option value="${escapeHtml(item.label)}" data-cat="${item.category}" data-dir="${item.is_directed ? 1 : 0}" ${item.label === labelDefault ? "selected" : ""}>${escapeHtml(item.label)}（${escapeHtml(AFFINITY_CATEGORIES[item.category].label)} · ${item.is_directed ? "有向" : "无向"}）</option>`
  ).join("");
  const isCustomLabel = !AFFINITY_STANDARD_LABELS.some((x) => x.label === labelDefault);

  bodyEl.innerHTML = `
    <form class="graph-form" onsubmit="event.preventDefault(); submitAffinityRelationForm(${editing ? editing.id : "null"})">
      <label>论文 A（有向关系中箭头起点）
        <select id="affSrcSelect">${paperOptions(srcDefault)}</select>
      </label>
      <label>论文 B（有向关系中箭头终点）
        <select id="affTgtSelect">${paperOptions(tgtDefault)}</select>
      </label>
      <label>两者关系类型（选完自动匹配颜色与方向）
        <select id="affPresetLabel" onchange="onAffinityPresetLabelChange(this)">
          ${presetOptions}
          <option value="__custom__" ${isCustomLabel ? "selected" : ""}>自定义短标签…</option>
        </select>
      </label>
      <label id="affCustomLabelWrap" style="${isCustomLabel ? "" : "display:none;"}">自定义短标签（最多 20 字）
        <input id="affCustomLabelInput" type="text" maxlength="20" value="${escapeHtml(isCustomLabel ? labelDefault : "")}" placeholder="例如：算子替换 / 数据复用" />
      </label>
      <label>一句话说明（可选）
        <textarea id="affRationaleInput" rows="3" placeholder="简述这两篇论文的承接、竞争或互补关系">${escapeHtml(editing?.rationale || "")}</textarea>
      </label>
      <details class="note-optional-fields">
        <summary>高级设置（亲疏度、颜色大类、方向与页码 · 可选）</summary>
        <div class="note-optional-body">
          <label>主大类（决定连线颜色）
            <select id="affCatSelect">
              <option value="evolution" ${catDefault === "evolution" ? "selected" : ""}>演进与继承（蓝）</option>
              <option value="comparison" ${catDefault === "comparison" ? "selected" : ""}>平行与对比（绿）</option>
              <option value="complement" ${catDefault === "complement" ? "selected" : ""}>互补与融合（紫）</option>
              <option value="association" ${catDefault === "association" ? "selected" : ""}>关联与背景（橙）</option>
            </select>
          </label>
          <label class="inline-check" style="flex-direction:row;align-items:center;gap:6px;">
            <input id="affDirectedCheck" type="checkbox" ${dirDefault ? "checked" : ""} style="width:auto;" />
            <span>有向关系（箭头指向 A → B）</span>
          </label>
          <label>综合亲疏度（0.0 ~ 1.0）
            <input id="affStrengthInput" type="number" min="0" max="1" step="0.05" value="${Number(strengthDefault).toFixed(2)}" />
          </label>
          <label>核验页码（可选）
            <input id="affEvidencePageInput" type="number" min="1" value="${editing?.evidence_page || ""}" placeholder="例如：11" />
          </label>
        </div>
      </details>
      <div class="drawer-actions">
        <button type="submit" class="btn btn-sm btn-primary">保存并锁定</button>
        <button type="button" class="btn btn-sm" onclick="renderAffinityDrawer()">取消</button>
      </div>
    </form>
  `;
}

function onAffinityPresetLabelChange(selectEl) {
  const val = selectEl.value;
  const wrap = el("affCustomLabelWrap");
  if (val === "__custom__") {
    if (wrap) wrap.style.display = "";
    return;
  }
  if (wrap) wrap.style.display = "none";
  const opt = selectEl.options[selectEl.selectedIndex];
  if (opt?.dataset.cat && el("affCatSelect")) el("affCatSelect").value = opt.dataset.cat;
  if (opt?.dataset.dir !== undefined && el("affDirectedCheck")) {
    el("affDirectedCheck").checked = opt.dataset.dir === "1";
  }
}

async function submitAffinityRelationForm(editEdgeId) {
  const topicId = state.currentTopicId;
  if (!topicId) return;
  const src = Number(el("affSrcSelect").value);
  const tgt = Number(el("affTgtSelect").value);
  if (src === tgt) {
    showToast("施动论文与被作用论文不能相同");
    return;
  }
  const preset = el("affPresetLabel").value;
  const label =
    preset === "__custom__" ? (el("affCustomLabelInput").value || "").trim() || "语义相关" : preset;
  const pageRaw = (el("affEvidencePageInput").value || "").trim();

  const payload = {
    source_paper_id: src,
    target_paper_id: tgt,
    relation_category: el("affCatSelect").value,
    relation_label: label,
    is_directed: Boolean(el("affDirectedCheck").checked),
    strength: Number(el("affStrengthInput").value || 0.75),
    rationale: (el("affRationaleInput").value || "").trim(),
    evidence_page: pageRaw ? Number(pageRaw) : null,
  };

  await performAction(async () => {
    const url = editEdgeId
      ? `/api/topics/${topicId}/graph/relations/${editEdgeId}`
      : `/api/topics/${topicId}/graph/relations`;
    const res = await apiFetch(url, {
      method: editEdgeId ? "PATCH" : "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    affinityState.data = res.graph;
    affinityState.selected = { kind: "edge", id: res.id };
    renderAffinityGraph();
    renderAffinityDrawer();
    showToast(editEdgeId ? "关系修正已保存并锁定" : "新关系已添加并锁定");
  }, "保存关系失败");
}

async function deleteAffinityRelation(relationId) {
  if (!confirm("确定删除这条论文关系连线吗？")) return;
  const topicId = state.currentTopicId;
  if (!topicId) return;
  await performAction(async () => {
    const res = await apiFetch(`/api/topics/${topicId}/graph/relations/${relationId}`, {
      method: "DELETE",
    });
    affinityState.data = res.graph;
    affinityState.selected = null;
    renderAffinityGraph();
    renderAffinityDrawer();
    showToast("关系连线已删除");
  }, "删除关系失败");
}

// ==================== 上下半区联动：图谱节点/连线 -> 下方 9 字段对比表 ====================

function renderCompareQueueBar() {
  const bar = el("compareQueueBar");
  if (!bar) return;
  const ids = Array.from(state.selectedPaperIds || []);
  if (ids.length === 0) {
    bar.hidden = true;
    bar.innerHTML = "";
    return;
  }

  const nodeMap = _affinityNodeMap();
  const chips = ids
    .map((pid) => {
      const p = nodeMap.get(pid) || (state.papers || []).find((x) => x.id === pid);
      const label = p ? `[P${pid}] ${p.short_label || p.title.slice(0, 24)}` : `[P${pid}]`;
      return `<span class="compare-chip">${escapeHtml(label)}<button type="button" aria-label="移除" onclick="removePaperFromCompareQueue(${pid})">×</button></span>`;
    })
    .join("");

  bar.hidden = false;
  bar.innerHTML = `
    <strong style="color:#1e3a8a;">待对比队列（${ids.length} 篇）：</strong>
    ${chips}
    <button type="button" class="text-link-btn" onclick="clearCompareQueue()">清空队列</button>
  `;
}

function addPaperToCompareQueue(paperId) {
  const pid = Number(paperId);
  state.selectedPaperIds.add(pid);
  if (el("compareScopeSelect")) el("compareScopeSelect").value = "selected";
  updateSelectedHint();
  updateAnalysisActions();
  renderCompareQueueBar();
  showToast(`已将 [P${pid}] 加入下方对比队列`);
  if (state.selectedPaperIds.size >= 2) {
    runCrossComparison();
    el("compareResultArea")?.scrollIntoView({ behavior: "smooth", block: "start" });
  }
}

function comparePaperPair(srcId, tgtId) {
  state.selectedPaperIds.clear();
  state.selectedPaperIds.add(Number(srcId));
  state.selectedPaperIds.add(Number(tgtId));
  if (el("compareScopeSelect")) el("compareScopeSelect").value = "selected";
  updateSelectedHint();
  updateAnalysisActions();
  renderCompareQueueBar();
  runCrossComparison();
  el("compareResultArea")?.scrollIntoView({ behavior: "smooth", block: "start" });
}

function removePaperFromCompareQueue(paperId) {
  state.selectedPaperIds.delete(Number(paperId));
  if (state.selectedPaperIds.size === 0 && el("compareScopeSelect")) {
    el("compareScopeSelect").value = "topic";
  }
  updateSelectedHint();
  updateAnalysisActions();
  renderCompareQueueBar();
}

function clearCompareQueue() {
  state.selectedPaperIds.clear();
  if (el("compareScopeSelect")) el("compareScopeSelect").value = "topic";
  updateSelectedHint();
  updateAnalysisActions();
  renderCompareQueueBar();
}
