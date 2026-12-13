import hashlib
import json
import re
import shutil
from pathlib import Path
from typing import Any

import pymupdf as fitz

from app.config import settings
from app.database import db_session, json_loads_safe, now_iso
from app.prompts import build_system_prompt, load_prompt_md
from app.services.ai_client import ai_client, parse_json_from_text

UNIFIED_SEMANTIC_FIELDS = [
    "research_problem",
    "motivation",
    "core_method",
    "innovation",
    "architecture",
    "dataset",
    "evaluation",
    "advantages",
    "limitations",
]

_INTERNAL_VLM_PAGE_OCR_INSTRUCTION = """请结合当前学术论文页面图像与底层参考文字，还原双栏/混排正确阅读顺序、转写数学公式（LaTeX）、识别图表，并标注候选核心架构主图的归一化坐标框 `bbox_1000` = [ymin, xmin, ymax, xmax] (0~1000)。
严格输出如下 JSON：
```json
{
  "ordered_markdown": "按人类正确阅读顺序还原的本页完整 Markdown",
  "blocks": [{"block_type": "heading|paragraph|formula|figure|table", "section": "章节", "position": "位置", "content": "原文或描述"}],
  "figures_tables": [{"label": "Figure 1", "kind": "main_architecture|sub_diagram|result_chart|data_table", "is_main_figure_candidate": true, "main_figure_score": 95, "bbox_1000": [120, 75, 480, 925], "position": "位置", "caption": "原始图注", "summary": "图表核心内容摘要"}],
  "formulas": [{"latex": "LaTeX表达式", "meaning": "符号与含义简述"}]
}
```
底层参考文本：
[[RAW_TEXT_HINT]]
"""


def compute_sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _extract_ordered_blocks_pymupdf(page: fitz.Page) -> tuple[str, list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """
    从 PyMuPDF 提取底层文本块，针对学术双栏排版按分栏规则排序，作为 VLM 的辅助输入及无 API Key 时的保底版面解析。
    """
    rect = page.rect
    mid_x = rect.width / 2.0
    raw_blocks = page.get_text("blocks")  # (x0, y0, x1, y1, text, block_no, block_type)

    text_items = []
    for b in raw_blocks:
        if len(b) >= 7 and b[6] == 0:
            txt = (b[4] or "").strip()
            if txt:
                x0, y0, x1, y1 = float(b[0]), float(b[1]), float(b[2]), float(b[3])
                # 判断通栏、左栏、右栏
                width = x1 - x0
                if width > rect.width * 0.62:
                    col_group = 0 if y0 < rect.height * 0.25 else 3
                    pos_label = "通栏区域"
                elif (x0 + x1) / 2.0 < mid_x:
                    col_group = 1
                    pos_label = "左栏"
                else:
                    col_group = 2
                    pos_label = "右栏"
                text_items.append((col_group, round(y0, 1), round(x0, 1), txt, pos_label))

    text_items.sort(key=lambda item: (item[0], item[1], item[2]))

    blocks: list[dict[str, Any]] = []
    figures_tables: list[dict[str, Any]] = []
    formulas: list[dict[str, Any]] = []
    current_section = "正文"
    md_lines: list[str] = []

    heading_pattern = re.compile(
        r"^(?:abstract|摘要|(?:\d+(?:\.\d+)*\.?\s+[A-Z\u4e00-\u9fff].{1,80})|(?:[IVX]+\.\s+[A-Z].{1,60})|(?:一|二|三|四|五|六)[、.．].{1,50})$",
        re.IGNORECASE,
    )
    fig_tab_pattern = re.compile(r"^(figure|fig\.|table|图|表)\s*\d+[:.：\s]", re.IGNORECASE)

    for _, _, _, txt, pos_label in text_items:
        compact = re.sub(r"\s+", " ", txt).strip()
        first_line = txt.splitlines()[0].strip()

        if len(compact) <= 90 and heading_pattern.match(first_line):
            current_section = first_line
            blocks.append(
                {
                    "block_type": "heading",
                    "section": current_section,
                    "position": pos_label,
                    "content": first_line,
                }
            )
            md_lines.append(f"## {first_line}")
        elif fig_tab_pattern.match(compact):
            is_table = compact.lower().startswith(("table", "表"))
            label_match = re.match(r"^((?:figure|fig\.|table|图|表)\s*\d+)", compact, re.IGNORECASE)
            label = label_match.group(1) if label_match else ("Table" if is_table else "Figure")
            figures_tables.append(
                {
                    "label": label,
                    "kind": "table" if is_table else "figure",
                    "position": pos_label,
                    "caption": compact[:240],
                    "summary": compact,
                }
            )
            blocks.append(
                {
                    "block_type": "table" if is_table else "figure",
                    "section": current_section,
                    "position": pos_label,
                    "content": compact,
                }
            )
            md_lines.append(f"> [{label}] {compact}")
        elif any(sym in compact for sym in ("=", "∑", "∫", "∈", "≤", "≥", "\\frac", "argmax", "argmin")) and len(compact) < 180:
            formulas.append({"latex": compact, "meaning": f"位于「{current_section}」章节的数学表达式"})
            blocks.append(
                {
                    "block_type": "formula",
                    "section": current_section,
                    "position": pos_label,
                    "content": compact,
                }
            )
            md_lines.append(f"$$\n{compact}\n$$")
        else:
            blocks.append(
                {
                    "block_type": "paragraph",
                    "section": current_section,
                    "position": pos_label,
                    "content": compact,
                }
            )
            md_lines.append(compact)

    return "\n\n".join(md_lines), blocks, figures_tables, formulas


def _heuristic_structured_extract(
    fallback_title: str,
    pages_data: list[dict[str, Any]],
) -> dict[str, Any]:
    """当未填写个人 API Key 时，基于论文版面章节与关键词规则提取 9 大统一语义字段、原文页码证据链与精读摘要。"""
    all_blocks: list[tuple[int, str, str]] = []
    for p in pages_data:
        pno = int(p["page_num"])
        for blk in p.get("blocks", []):
            content = (blk.get("content") or "").strip()
            section = (blk.get("section") or "").strip()
            if content and len(content) >= 15:
                all_blocks.append((pno, section, content))

    def find_best_evidence(
        keywords: list[str], section_hints: list[str], default_missing: str = "未报告"
    ) -> tuple[str, dict[str, Any]]:
        for pno, sec, content in all_blocks:
            sec_low = sec.lower()
            cnt_low = content.lower()
            if any(h in sec_low for h in section_hints) or any(k in cnt_low for k in keywords):
                quote = content[:220]
                return content[:360], {
                    "status": "extracted",
                    "page": pno,
                    "section": sec or "正文",
                    "quote": quote,
                    "element_ref": "",
                }
        return default_missing, {
            "status": default_missing,
            "page": None,
            "section": "",
            "quote": "",
            "element_ref": "",
        }

    detected_title = fallback_title
    if pages_data:
        first_blocks = pages_data[0].get("blocks", [])
        for b in first_blocks[:4]:
            txt = (b.get("content") or "").strip()
            if 8 <= len(txt) <= 180 and not txt.lower().startswith(("abstract", "摘要")):
                detected_title = txt
                break

    abstract_val, _ = find_best_evidence(["abstract", "摘要", "we propose", "本文提出", "this paper"], ["abstract", "摘要"], "未提取")
    problem_val, problem_ev = find_best_evidence(
        ["problem", "challenge", "task", "aim to", "研究问题", "挑战", "针对", "address"],
        ["introduction", "引言", "abstract", "摘要"],
        "未提取",
    )
    motivation_val, motivation_ev = find_best_evidence(
        ["however", "existing", "lack", "suffer from", "然而", "现有方法", "不足", "痛点"],
        ["introduction", "related", "引言", "背景"],
        "未提取",
    )
    method_val, method_ev = find_best_evidence(
        ["propose", "method", "algorithm", "mechanism", "update", "提出", "算法", "机制", "方法"],
        ["method", "approach", "methodology", "方法"],
        "未提取",
    )
    innovation_val, innovation_ev = find_best_evidence(
        ["contribution", "novel", "innovation", "designing", "unify", "主要贡献", "创新"],
        ["introduction", "引言"],
        "未提取",
    )
    arch_val, arch_ev = find_best_evidence(
        ["architecture", "framework", "figure 1", "module", "pipeline", "架构", "框架", "模块"],
        ["architecture", "framework", "method", "模型", "架构"],
        "未提取",
    )
    dataset_val, dataset_ev = find_best_evidence(
        ["dataset", "benchmark", "corpus", "evaluated on", "数据集", "基准"],
        ["experiment", "dataset", "setup", "evaluation", "实验"],
        "未报告",
    )
    eval_val, eval_ev = find_best_evidence(
        ["outperform", "accuracy", "f1", "exact match", "bleu", "metric", "table 1", "实验结果", "指标"],
        ["result", "experiment", "evaluation", "结果", "实验"],
        "未报告",
    )
    adv_val, adv_ev = find_best_evidence(
        ["outperform", "efficient", "fast", "reduce", "superior", "优势", "优于", "提升", "降低"],
        ["result", "analysis", "experiment", "实验"],
        "未提取",
    )
    limit_val, limit_ev = find_best_evidence(
        ["limitation", "future work", "drawback", "cost", "局限", "不足", "未来工作"],
        ["limitation", "discussion", "conclusion", "局限", "结论"],
        "未报告",
    )

    full_text = "\n".join(c for _, _, c in all_blocks[:30])
    year_match = re.search(r"\b(201\d|202\d)\b", full_text)
    year_str = year_match.group(1) if year_match else ""

    summary_md = (
        f"### 《{detected_title}》结构化精读总结\n"
        f"- **研究问题**：{problem_val}\n"
        f"- **研究动机**：{motivation_val}\n"
        f"- **核心方法**：{method_val}\n"
        f"- **模型架构**：{arch_val}\n"
        f"- **评测与结果**：数据集 `{dataset_val}`；表现 `{eval_val}`\n"
        f"- **局限性**：{limit_val}"
    )

    return {
        "metadata": {
            "title": detected_title,
            "authors": "",
            "year": year_str,
            "venue": "",
            "abstract": abstract_val if abstract_val != "未提取" else (pages_data[0]["ordered_markdown"][:400] if pages_data else ""),
        },
        "fields": {
            "research_problem": problem_val,
            "motivation": motivation_val,
            "core_method": method_val,
            "innovation": innovation_val,
            "architecture": arch_val,
            "dataset": dataset_val,
            "evaluation": eval_val,
            "advantages": adv_val,
            "limitations": limit_val,
        },
        "field_evidences": {
            "research_problem": problem_ev,
            "motivation": motivation_ev,
            "core_method": method_ev,
            "innovation": innovation_ev,
            "architecture": arch_ev,
            "dataset": dataset_ev,
            "evaluation": eval_ev,
            "advantages": adv_ev,
            "limitations": limit_ev,
        },
        "summary_markdown": summary_md,
    }


def _build_chunks_from_pages(pages_data: list[dict[str, Any]], max_chars: int = 650) -> list[dict[str, Any]]:
    chunks: list[dict[str, Any]] = []
    chunk_idx = 0

    for page in pages_data:
        pno = int(page["page_num"])
        buf_texts: list[str] = []
        buf_section = "正文"
        buf_len = 0

        for blk in page.get("blocks", []):
            btype = blk.get("block_type", "paragraph")
            sec = (blk.get("section") or buf_section or "正文").strip()
            content = (blk.get("content") or "").strip()
            if not content:
                continue

            if btype in {"figure", "table", "formula"}:
                if buf_texts:
                    chunks.append(
                        {
                            "page_num": pno,
                            "chunk_index": chunk_idx,
                            "chunk_type": "text",
                            "section": buf_section,
                            "content": "\n".join(buf_texts),
                        }
                    )
                    chunk_idx += 1
                    buf_texts = []
                    buf_len = 0

                chunks.append(
                    {
                        "page_num": pno,
                        "chunk_index": chunk_idx,
                        "chunk_type": "formula" if btype == "formula" else "figure_table",
                        "section": sec,
                        "content": content,
                    }
                )
                chunk_idx += 1
                continue

            if buf_len + len(content) > max_chars and buf_texts:
                chunks.append(
                    {
                        "page_num": pno,
                        "chunk_index": chunk_idx,
                        "chunk_type": "text",
                        "section": buf_section,
                        "content": "\n".join(buf_texts),
                    }
                )
                chunk_idx += 1
                buf_texts = []
                buf_len = 0

            buf_section = sec
            buf_texts.append(content)
            buf_len += len(content)

        if buf_texts:
            chunks.append(
                {
                    "page_num": pno,
                    "chunk_index": chunk_idx,
                    "chunk_type": "text",
                    "section": buf_section,
                    "content": "\n".join(buf_texts),
                }
            )
            chunk_idx += 1

        # 将 VLM 深度解读的图表摘要也单独作为可检索块入库
        for ft in page.get("figures_tables", []):
            label = ft.get("label", "图表")
            caption = ft.get("caption", "")
            summary = ft.get("summary", "")
            combined = f"[{label}] 图注：{caption}\n解读：{summary}".strip()
            if combined and summary and summary != caption:
                chunks.append(
                    {
                        "page_num": pno,
                        "chunk_index": chunk_idx,
                        "chunk_type": "figure_table",
                        "section": label,
                        "content": combined,
                    }
                )
                chunk_idx += 1

    return chunks


def _bbox1000_to_fitz_rect(bbox_1000: Any, page_rect: fitz.Rect) -> fitz.Rect | None:
    """将 VLM 返回的 [ymin, xmin, ymax, xmax] (0~1000) 归一化坐标转换为 PDF 页面裁剪矩形。"""
    if not isinstance(bbox_1000, (list, tuple)) or len(bbox_1000) != 4:
        return None
    try:
        ymin, xmin, ymax, xmax = [float(v) for v in bbox_1000]
    except (TypeError, ValueError):
        return None

    if ymax <= ymin or xmax <= xmin:
        return None

    w, h = page_rect.width, page_rect.height
    pad = 8.0
    x0 = max(0.0, (xmin / 1000.0) * w - pad)
    y0 = max(0.0, (ymin / 1000.0) * h - pad)
    x1 = min(w, (xmax / 1000.0) * w + pad)
    y1 = min(h, (ymax / 1000.0) * h + pad)
    if (x1 - x0) < 60 or (y1 - y0) < 45:
        return None
    return fitz.Rect(x0, y0, x1, y1)


def _rect_to_bbox1000(rect: fitz.Rect, page_rect: fitz.Rect) -> list[int]:
    w = max(page_rect.width, 1.0)
    h = max(page_rect.height, 1.0)
    return [
        max(0, min(1000, int(round(rect.y0 / h * 1000)))),
        max(0, min(1000, int(round(rect.x0 / w * 1000)))),
        max(0, min(1000, int(round(rect.y1 / h * 1000)))),
        max(0, min(1000, int(round(rect.x1 / w * 1000)))),
    ]


def _collect_page_visual_elements(page: fitz.Page) -> list[fitz.Rect]:
    """收集页面内所有嵌入位图与矢量绘图元素矩形（兼容 arXiv LaTeX 矢量图与位图插图）。"""
    pw, ph = page.rect.width, page.rect.height
    visual_rects: list[fitz.Rect] = []

    for img_info in page.get_images(full=True):
        xref = img_info[0]
        try:
            for r in page.get_image_rects(xref):
                if r.width >= 30 and r.height >= 25:
                    visual_rects.append(r)
        except Exception:
            continue

    try:
        for d in page.get_drawings():
            r = d.get("rect")
            if not r:
                continue
            rect = fitz.Rect(r)
            # 过滤页眉页脚细横线、微小圆点与整页外边框
            if rect.width < 6 and rect.height < 6:
                continue
            if rect.height < 3.5 and rect.width > pw * 0.4:
                continue
            if rect.width > pw * 0.95 and rect.height > ph * 0.95:
                continue
            visual_rects.append(rect)
    except Exception:
        pass

    return visual_rects


def _detect_pymupdf_main_figure_candidates(doc: fitz.Document) -> list[dict[str, Any]]:
    """
    从 PDF 前 6 页基于视觉元素聚类 + Figure 题注关键词，定位候选「论文主图（Main Architecture Figure）」。
    """
    candidates: list[dict[str, Any]] = []
    fig_cap_re = re.compile(r"^(figure|fig\.|图)\s*(\d+)\s*[:.：\-—\s]", re.IGNORECASE)
    arch_kw_re = re.compile(
        r"(overview|architecture|framework|pipeline|overall|system|illustration|workflow|diagram|mechanism|总体|整体|架构|框架|流程|示意图|结构图)",
        re.IGNORECASE,
    )

    scan_pages = min(len(doc), 6)
    for idx in range(scan_pages):
        page_num = idx + 1
        page = doc[idx]
        pw, ph = page.rect.width, page.rect.height
        visual_rects = _collect_page_visual_elements(page)
        raw_blocks = page.get_text("blocks")

        for b in raw_blocks:
            if len(b) < 7 or b[6] != 0:
                continue
            txt = re.sub(r"\s+", " ", (b[4] or "").strip())
            m = fig_cap_re.match(txt)
            if not m:
                continue

            fig_num = int(m.group(2))
            cap_rect = fitz.Rect(float(b[0]), float(b[1]), float(b[2]), float(b[3]))

            # 寻找位于该 Figure 题注上方的所有图像与矢量图块
            above_rects = [
                r
                for r in visual_rects
                if r.y1 <= cap_rect.y1 + 18
                and r.y0 >= max(24.0, cap_rect.y0 - ph * 0.62)
                and r.x1 >= cap_rect.x0 - 80
                and r.x0 <= cap_rect.x1 + 80
            ]

            if above_rects:
                union_r = fitz.Rect(above_rects[0])
                for r in above_rects[1:]:
                    union_r.include_rect(r)
                # 连同底部题注一起包裹，使单独保存的主图自带清晰题注说明
                union_r.include_rect(cap_rect)
                clip_rect = fitz.Rect(
                    max(18.0, union_r.x0 - 8.0),
                    max(18.0, union_r.y0 - 8.0),
                    min(pw - 18.0, union_r.x1 + 8.0),
                    min(ph - 18.0, union_r.y1 + 6.0),
                )
            else:
                # 若 PDF 未包含独立位图指令，截取题注上方核心版面区域及题注本身
                clip_rect = fitz.Rect(
                    max(28.0, min(cap_rect.x0 - 10.0, pw * 0.08)),
                    max(35.0, cap_rect.y0 - min(220.0, ph * 0.32)),
                    min(pw - 28.0, max(cap_rect.x1 + 15.0, pw * 0.92)),
                    min(ph - 24.0, cap_rect.y1 + 10.0),
                )

            score = 78 if fig_num == 1 else (68 if fig_num == 2 else 50)
            if arch_kw_re.search(txt):
                score += 20
            if page_num <= 3:
                score += 10
            if above_rects:
                score += 8

            candidates.append(
                {
                    "page_num": page_num,
                    "label": f"Figure {fig_num}",
                    "caption": txt[:320],
                    "rect": clip_rect,
                    "bbox_1000": _rect_to_bbox1000(clip_rect, page.rect),
                    "score": score,
                    "initial_summary": txt,
                }
            )

    # 若前几页没有标准 Figure 1 文字题注，但首页/次页有大尺寸嵌入主图，也作为保底候选
    if not candidates:
        for idx in range(min(len(doc), 3)):
            page = doc[idx]
            big_imgs = [r for r in _collect_page_visual_elements(page) if r.width > 160 and r.height > 100]
            if big_imgs:
                union_r = fitz.Rect(big_imgs[0])
                for r in big_imgs[1:]:
                    union_r.include_rect(r)
                candidates.append(
                    {
                        "page_num": idx + 1,
                        "label": "Main Figure",
                        "caption": f"第 {idx + 1} 页核心插图",
                        "rect": union_r,
                        "bbox_1000": _rect_to_bbox1000(union_r, page.rect),
                        "score": 55,
                        "initial_summary": f"提取自论文第 {idx + 1} 页的核心图形区域",
                    }
                )
                break

    candidates.sort(key=lambda c: c["score"], reverse=True)
    return candidates


def _extract_and_save_main_figure(
    doc: fitz.Document,
    paper_id: int,
    pages_data: list[dict[str, Any]],
    use_real_api: bool,
    vlm_errors: list[str],
) -> dict[str, Any]:
    """
    结合 VLM 视觉候选框与 PyMuPDF 矢量/位图几何定位，选出整篇论文最重要的「核心主图」，
    以 220 DPI 高清单独裁剪保存到 `storage/main_figures/paper_{id}_main.png`，并生成主图深度导读。
    """
    pymupdf_cands = _detect_pymupdf_main_figure_candidates(doc)
    best_cand: dict[str, Any] | None = None

    # 汇总 VLM 识别出的候选主图
    vlm_cands: list[dict[str, Any]] = []
    for p in pages_data:
        pno = int(p["page_num"])
        if pno > len(doc):
            continue
        page_obj = doc[pno - 1]
        for ft in p.get("figures_tables", []):
            kind = str(ft.get("kind") or "").lower()
            if kind in {"table", "data_table"}:
                continue
            raw_score = ft.get("main_figure_score")
            try:
                score = float(raw_score) if raw_score is not None else (88.0 if ft.get("is_main_figure_candidate") else 45.0)
            except (TypeError, ValueError):
                score = 80.0 if ft.get("is_main_figure_candidate") else 45.0

            if kind == "main_architecture" or ft.get("is_main_figure_candidate"):
                score += 15.0
            if pno <= 3:
                score += 8.0

            rect = _bbox1000_to_fitz_rect(ft.get("bbox_1000"), page_obj.rect)
            # 若 VLM 判定为主图但未给合法 bbox，借用同页 PyMuPDF 几何检测框
            if rect is None:
                same_page_geo = [c for c in pymupdf_cands if c["page_num"] == pno]
                if same_page_geo:
                    rect = same_page_geo[0]["rect"]

            if rect is not None:
                vlm_cands.append(
                    {
                        "page_num": pno,
                        "label": str(ft.get("label") or "Figure 1"),
                        "caption": str(ft.get("caption") or ""),
                        "rect": rect,
                        "bbox_1000": _rect_to_bbox1000(rect, page_obj.rect),
                        "score": score,
                        "initial_summary": str(ft.get("summary") or ft.get("caption") or ""),
                    }
                )

    vlm_cands.sort(key=lambda c: c["score"], reverse=True)
    if vlm_cands and vlm_cands[0]["score"] >= 60:
        best_cand = vlm_cands[0]
    elif pymupdf_cands:
        best_cand = pymupdf_cands[0]
    elif vlm_cands:
        best_cand = vlm_cands[0]

    if not best_cand:
        return {
            "main_figure_path": "",
            "main_figure_page": None,
            "main_figure_label": "",
            "main_figure_caption": "",
            "main_figure_bbox": [],
            "main_figure_analysis": {},
        }

    target_page_idx = int(best_cand["page_num"]) - 1
    page = doc[target_page_idx]
    zoom = settings.main_figure_dpi / 72.0
    pix = page.get_pixmap(matrix=fitz.Matrix(zoom, zoom), clip=best_cand["rect"], alpha=False)

    out_path = settings.main_figure_dir / f"paper_{paper_id}_main.png"
    pix.save(str(out_path))

    analysis_obj: dict[str, Any] = {
        "overview": best_cand["initial_summary"] or best_cand["caption"] or "已单独高清裁剪保存论文核心主图。",
        "reading_guide": f"对应原文第 {best_cand['page_num']} 页 {best_cand['label']}。",
    }

    return {
        "main_figure_path": str(out_path),
        "main_figure_page": int(best_cand["page_num"]),
        "main_figure_label": best_cand["label"],
        "main_figure_caption": best_cand["caption"],
        "main_figure_bbox": best_cand["bbox_1000"],
        "main_figure_analysis": analysis_obj,
    }


def update_paper_main_figure_manually(
    paper_id: int,
    page_num: int,
    bbox_1000: list[float] | None = None,
    label: str = "Figure (指定主图)",
    caption: str = "",
) -> dict[str, Any]:
    """支持用户手动指定某一页（及可选区域）重新裁剪并单独保存为该论文的主图。"""
    with db_session() as conn:
        paper = conn.execute("SELECT pdf_path, page_count FROM papers WHERE id = ?", (paper_id,)).fetchone()
        if not paper:
            raise ValueError("论文不存在")
        if page_num < 1 or page_num > int(paper["page_count"]):
            raise ValueError(f"页码超出范围 (1~{paper['page_count']})")
        pdf_path = Path(paper["pdf_path"])

    doc = fitz.open(str(pdf_path))
    try:
        page = doc[page_num - 1]
        rect = _bbox1000_to_fitz_rect(bbox_1000, page.rect) if bbox_1000 else None
        if rect is None:
            vis = _collect_page_visual_elements(page)
            if vis:
                rect = fitz.Rect(vis[0])
                for r in vis[1:]:
                    rect.include_rect(r)
                rect = fitz.Rect(
                    max(15.0, rect.x0 - 8.0),
                    max(15.0, rect.y0 - 8.0),
                    min(page.rect.width - 15.0, rect.x1 + 8.0),
                    min(page.rect.height - 15.0, rect.y1 + 8.0),
                )
            else:
                rect = fitz.Rect(25.0, 40.0, page.rect.width - 25.0, page.rect.height * 0.58)

        zoom = settings.main_figure_dpi / 72.0
        pix = page.get_pixmap(matrix=fitz.Matrix(zoom, zoom), clip=rect, alpha=False)
        out_path = settings.main_figure_dir / f"paper_{paper_id}_main.png"
        pix.save(str(out_path))
        final_bbox = _rect_to_bbox1000(rect, page.rect)
    finally:
        doc.close()

    analysis_obj: dict[str, Any] = {
        "overview": caption or f"已将第 {page_num} 页指定区域单独保存为论文核心主图。",
        "reading_guide": f"位于原文第 {page_num} 页。",
    }

    with db_session() as conn:
        conn.execute(
            """
            UPDATE papers
            SET main_figure_path = ?,
                main_figure_page = ?,
                main_figure_label = ?,
                main_figure_caption = COALESCE(NULLIF(?, ''), main_figure_caption),
                main_figure_bbox_json = ?,
                main_figure_analysis_json = ?,
                updated_at = ?
            WHERE id = ?
            """,
            (
                str(out_path),
                page_num,
                label,
                caption,
                json.dumps(final_bbox),
                json.dumps(analysis_obj, ensure_ascii=False),
                now_iso(),
                paper_id,
            ),
        )
    return get_paper_detail(paper_id)  # type: ignore[return-value]


def import_pdf_to_topic(file_name: str, pdf_bytes: bytes, topic_id: int | None = None) -> dict[str, Any]:
    """
    将 PDF 论文导入指定的领域文件夹（Zotero 式文件夹隔离管理）：
    - 每个文件夹独立管理其内部的文献 PDF；同一文件夹内若重复上传同一 PDF 则自动跳过重复入库。
    """
    if topic_id is None:
        raise ValueError("请先选择或创建一个领域文献文件夹后再上传 PDF。")

    file_hash = compute_sha256(pdf_bytes)
    clean_name = Path(file_name).name
    stem_title = Path(clean_name).stem

    with db_session() as conn:
        existing = conn.execute(
            "SELECT * FROM papers WHERE folder_id = ? AND file_hash = ?",
            (topic_id, file_hash),
        ).fetchone()
        duplicate_in_folder = False
        if existing:
            paper_id = int(existing["id"])
            duplicate_in_folder = True
        else:
            saved_pdf_path = settings.pdf_dir / f"folder{topic_id}_{file_hash[:12]}_{clean_name}"
            saved_pdf_path.write_bytes(pdf_bytes)

            doc = fitz.open(stream=pdf_bytes, filetype="pdf")
            page_count = len(doc)
            meta_title = (doc.metadata or {}).get("title") or ""
            meta_author = (doc.metadata or {}).get("author") or ""
            doc.close()

            initial_title = meta_title.strip() if len(meta_title.strip()) >= 4 else stem_title
            ts = now_iso()
            cur = conn.execute(
                """
                INSERT INTO papers (
                    folder_id, title, authors, year, venue, abstract,
                    file_name, file_hash, pdf_path, page_count,
                    parse_status, parse_mode, parse_progress, parse_error,
                    created_at, updated_at
                ) VALUES (?, ?, ?, '', '', '', ?, ?, ?, ?, 'pending', 'pending', '待解析', '', ?, ?)
                """,
                (topic_id, initial_title, meta_author.strip(), clean_name, file_hash, str(saved_pdf_path), page_count, ts, ts),
            )
            paper_id = int(cur.lastrowid)

        conn.execute(
            "INSERT OR IGNORE INTO topic_papers (topic_id, paper_id, added_at) VALUES (?, ?, ?)",
            (topic_id, paper_id, now_iso()),
        )

    return {"paper_id": paper_id, "reused": duplicate_in_folder}


def run_paper_parsing_pipeline(paper_id: int) -> dict[str, Any]:
    """
    执行完整的多模态论文解析流水线：
    Step 1: PyMuPDF 逐页渲染 PNG 图像 + 双栏底层文本排序提取
    Step 2: 调用 VLM (deepseek-v4.1-flash-1017) 逐页执行版面分析（阅读顺序、章节、公式、图表解读）
    Step 3: 调用 LLM (deepseek-v4.1-flash-1017) 抽取统一语义字段 + 原文页码与原句溯源证据链
    Step 4: 调用 DashScope Embedding (qwen3.7-text-embedding) 进行语义向量化入库
    Step 5: 自动同步更新该论文所属全部专题的知识图谱
    支持状态机管理：processing -> completed / partial / failed，且支持失败或填 Key 后重试。
    """
    with db_session() as conn:
        paper = conn.execute("SELECT * FROM papers WHERE id = ?", (paper_id,)).fetchone()
        if not paper:
            raise ValueError(f"论文不存在: id={paper_id}")
        pdf_path = Path(paper["pdf_path"])
        fallback_title = paper["title"]
        conn.execute(
            """
            UPDATE papers
            SET parse_status = 'processing', parse_progress = '正在渲染 PDF 页面...', parse_error = '', updated_at = ?
            WHERE id = ?
            """,
            (now_iso(), paper_id),
        )

    use_real_api = ai_client.is_configured
    vlm_errors: list[str] = []
    pages_data: list[dict[str, Any]] = []

    try:
        if not pdf_path.exists():
            raise FileNotFoundError(f"PDF 原文件不存在: {pdf_path}")

        doc = fitz.open(str(pdf_path))
        total_pages = len(doc)
        paper_img_dir = settings.page_img_dir / f"paper_{paper_id}"
        paper_img_dir.mkdir(parents=True, exist_ok=True)

        zoom = settings.pdf_render_dpi / 72.0
        matrix = fitz.Matrix(zoom, zoom)

        for idx in range(total_pages):
            page_num = idx + 1
            with db_session() as conn:
                conn.execute(
                    "UPDATE papers SET parse_progress = ?, updated_at = ? WHERE id = ?",
                    (f"版面分析中 ({page_num}/{total_pages} 页)...", now_iso(), paper_id),
                )

            page = doc[idx]
            pix = page.get_pixmap(matrix=matrix, alpha=False)
            img_path = paper_img_dir / f"page_{page_num:03d}.png"
            pix.save(str(img_path))

            ordered_md_local, local_blocks, local_ft, local_formulas = _extract_ordered_blocks_pymupdf(page)
            raw_pdf_text = page.get_text("text") or ordered_md_local
            parse_source = "pdf_text_fallback"
            ordered_md = ordered_md_local
            blocks = local_blocks
            figures_tables = local_ft
            formulas = local_formulas

            # 入库固定 Workflow 第一步：调用 VLM 执行版面解析与核心主图坐标检测
            if use_real_api and page_num <= settings.max_vlm_pages_per_paper:
                try:
                    prompt = _INTERNAL_VLM_PAGE_OCR_INSTRUCTION.replace("[[RAW_TEXT_HINT]]", ordered_md_local[:3500])
                    vlm_raw = ai_client.call_vlm_with_image(
                        prompt=prompt,
                        image_path_or_url=img_path,
                        system_prompt=build_system_prompt(),
                    )
                    parsed_vlm = parse_json_from_text(vlm_raw, default=None)
                    if isinstance(parsed_vlm, dict):
                        ordered_md = parsed_vlm.get("ordered_markdown") or ordered_md_local
                        blocks = parsed_vlm.get("blocks") or local_blocks
                        figures_tables = parsed_vlm.get("figures_tables") or local_ft
                        formulas = parsed_vlm.get("formulas") or local_formulas
                        parse_source = f"vlm:{settings.get_effective_vlm_model()}"
                    elif vlm_raw:
                        ordered_md = vlm_raw
                        parse_source = f"vlm_text:{settings.get_effective_vlm_model()}"
                except Exception as exc:
                    vlm_errors.append(f"第 {page_num} 页 VLM 解析降级: {exc}")

            pages_data.append(
                {
                    "page_num": page_num,
                    "image_path": str(img_path),
                    "raw_pdf_text": raw_pdf_text,
                    "ordered_markdown": ordered_md,
                    "blocks": blocks,
                    "figures_tables": figures_tables,
                    "formulas": formulas,
                    "parse_source": parse_source,
                }
            )

        # Step 2.5: 单独裁剪并保存论文最重要的「核心主图（Main Architecture Figure）」+ VLM 深度解构
        with db_session() as conn:
            conn.execute(
                "UPDATE papers SET parse_progress = '正在定位并单独高清保存论文核心主图...', updated_at = ? WHERE id = ?",
                (now_iso(), paper_id),
            )
        main_fig_info = _extract_and_save_main_figure(
            doc=doc,
            paper_id=paper_id,
            pages_data=pages_data,
            use_real_api=use_real_api,
            vlm_errors=vlm_errors,
        )
        doc.close()

        # Step 3: 统一语义字段与证据链抽取
        with db_session() as conn:
            conn.execute(
                "UPDATE papers SET parse_progress = '正在抽取结构化语义字段与原文证据...', updated_at = ? WHERE id = ?",
                (now_iso(), paper_id),
            )

        structured_result: dict[str, Any] | None = None
        extraction_mode = "local_heuristic_no_api_key"

        if use_real_api:
            try:
                assembled_pages = []
                for p in pages_data:
                    ft_desc = ""
                    if p["figures_tables"]:
                        ft_desc = "\n[本页图表解读]: " + json.dumps(p["figures_tables"], ensure_ascii=False)
                    assembled_pages.append(
                        f"=== [Page {p['page_num']}] ===\n{p['ordered_markdown'][:3000]}{ft_desc}"
                    )
                combined_content = "\n\n".join(assembled_pages)[:42000]
                llm_raw = ai_client.call_llm_chat(
                    user_prompt=load_prompt_md(
                        "paper_summary.md",
                        {"PAPER_PAGES_CONTENT": combined_content},
                    ),
                    system_prompt=build_system_prompt(),
                )
                parsed_struct = parse_json_from_text(llm_raw, default=None)
                if isinstance(parsed_struct, dict) and "fields" in parsed_struct:
                    structured_result = parsed_struct
                    extraction_mode = f"llm:{settings.get_effective_llm_model()}"
                else:
                    vlm_errors.append("LLM 结构化抽取返回格式异常，已回退本地规则提取")
            except Exception as exc:
                vlm_errors.append(f"LLM 结构化抽取失败: {exc}")

        if structured_result is None:
            structured_result = _heuristic_structured_extract(fallback_title, pages_data)

        # Step 4: 构建分块并调用 Embedding 模型生成语义向量
        with db_session() as conn:
            conn.execute(
                "UPDATE papers SET parse_progress = '正在生成文本与图表语义向量索引...', updated_at = ? WHERE id = ?",
                (now_iso(), paper_id),
            )

        chunks = _build_chunks_from_pages(pages_data)
        # 将单独提取的主图解读作为高优独立知识块加入向量库，确保问答与跨篇对比能直接检索主图信息
        if main_fig_info["main_figure_path"] and main_fig_info["main_figure_page"]:
            mf_analysis = main_fig_info["main_figure_analysis"] or {}
            mf_text = (
                f"[论文核心主图 {main_fig_info['main_figure_label']}]\n"
                f"原始题注：{main_fig_info['main_figure_caption']}\n"
                f"框架概述：{mf_analysis.get('overview', '')}\n"
                f"数据流向：{mf_analysis.get('data_flow', '')}"
            ).strip()
            chunks.append(
                {
                    "page_num": int(main_fig_info["main_figure_page"]),
                    "chunk_index": len(chunks),
                    "chunk_type": "main_figure",
                    "section": main_fig_info["main_figure_label"] or "Main Figure",
                    "content": mf_text,
                }
            )
        chunk_texts = [c["content"] for c in chunks]
        try:
            vectors, emb_model_used = ai_client.embed_texts(chunk_texts)
        except Exception as exc:
            vlm_errors.append(f"DashScope 向量化降级为本地向量: {exc}")
            from app.services.ai_client import local_fallback_embedding

            vectors = [local_fallback_embedding(t) for t in chunk_texts]
            emb_model_used = "local-ngram-fallback"

        # Step 5: 事务写入页面、9大统一语义字段、缓存结构化摘要、向量块与论文状态
        meta = structured_result.get("metadata") or {}
        fields = structured_result.get("fields") or {}
        evidences = structured_result.get("field_evidences") or {}
        summary_markdown = str(structured_result.get("summary_markdown") or "").strip()

        normalized_fields: dict[str, str] = {}
        for f_name in UNIFIED_SEMANTIC_FIELDS:
            val = str(fields.get(f_name) or "").strip()
            default_tag = "未报告" if f_name in {"dataset", "evaluation", "limitations"} else "未提取"
            normalized_fields[f_name] = val if val else default_tag
            if f_name not in evidences or not isinstance(evidences[f_name], dict):
                evidences[f_name] = {
                    "status": default_tag if not val else "extracted",
                    "page": None,
                    "section": "",
                    "quote": "",
                    "element_ref": "",
                }

        if not summary_markdown:
            summary_markdown = (
                f"### 论文结构化总结\n"
                f"- **研究问题 (Research Problem)**：{normalized_fields['research_problem']}\n"
                f"- **研究动机 (Motivation)**：{normalized_fields['motivation']}\n"
                f"- **核心方法 (Core Method)**：{normalized_fields['core_method']}\n"
                f"- **创新点 (Innovation)**：{normalized_fields['innovation']}\n"
                f"- **模型架构 (Architecture)**：{normalized_fields['architecture']}\n"
                f"- **数据集与评测 (Dataset & Evaluation)**：{normalized_fields['dataset']} | {normalized_fields['evaluation']}\n"
                f"- **方法优势 (Advantages)**：{normalized_fields['advantages']}\n"
                f"- **局限性 (Limitations)**：{normalized_fields['limitations']}"
            )

        final_status = "partial" if (use_real_api and vlm_errors) else "completed"
        parse_mode = "api" if use_real_api else "fallback_no_key"
        progress_msg = (
            "解析完成（真实 VLM + LLM + Embedding API）"
            if (use_real_api and not vlm_errors)
            else (
                "部分完成（含降级项）"
                if vlm_errors
                else "解析完成（当前未填 API Key，已使用本地规则与离线向量演示模式）"
            )
        )

        with db_session() as conn:
            conn.execute("DELETE FROM paper_pages WHERE paper_id = ?", (paper_id,))
            conn.execute("DELETE FROM paper_chunks WHERE paper_id = ?", (paper_id,))

            for p in pages_data:
                conn.execute(
                    """
                    INSERT INTO paper_pages (
                        paper_id, page_num, image_path, raw_pdf_text, vlm_markdown,
                        layout_blocks_json, figures_tables_json, formulas_json, parse_source
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        paper_id,
                        p["page_num"],
                        p["image_path"],
                        p["raw_pdf_text"],
                        p["ordered_markdown"],
                        json.dumps(p["blocks"], ensure_ascii=False),
                        json.dumps(p["figures_tables"], ensure_ascii=False),
                        json.dumps(p["formulas"], ensure_ascii=False),
                        p["parse_source"],
                    ),
                )

            for chunk, vec in zip(chunks, vectors):
                conn.execute(
                    """
                    INSERT INTO paper_chunks (
                        paper_id, page_num, chunk_index, chunk_type,
                        section, content, embedding_json, embedding_model
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        paper_id,
                        chunk["page_num"],
                        chunk["chunk_index"],
                        chunk["chunk_type"],
                        chunk["section"],
                        chunk["content"],
                        json.dumps(vec),
                        emb_model_used,
                    ),
                )

            conn.execute(
                """
                INSERT INTO paper_structured_fields (
                    paper_id, research_problem, motivation, core_method, innovation,
                    architecture, dataset, evaluation, advantages, limitations,
                    summary_markdown, field_evidences_json, extraction_mode, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(paper_id) DO UPDATE SET
                    research_problem = excluded.research_problem,
                    motivation = excluded.motivation,
                    core_method = excluded.core_method,
                    innovation = excluded.innovation,
                    architecture = excluded.architecture,
                    dataset = excluded.dataset,
                    evaluation = excluded.evaluation,
                    advantages = excluded.advantages,
                    limitations = excluded.limitations,
                    summary_markdown = excluded.summary_markdown,
                    field_evidences_json = excluded.field_evidences_json,
                    extraction_mode = excluded.extraction_mode,
                    updated_at = excluded.updated_at
                """,
                (
                    paper_id,
                    normalized_fields["research_problem"],
                    normalized_fields["motivation"],
                    normalized_fields["core_method"],
                    normalized_fields["innovation"],
                    normalized_fields["architecture"],
                    normalized_fields["dataset"],
                    normalized_fields["evaluation"],
                    normalized_fields["advantages"],
                    normalized_fields["limitations"],
                    summary_markdown,
                    json.dumps(evidences, ensure_ascii=False),
                    extraction_mode,
                    now_iso(),
                ),
            )

            extracted_title = (meta.get("title") or "").strip()
            final_title = extracted_title if len(extracted_title) >= 4 else fallback_title
            conn.execute(
                """
                UPDATE papers
                SET title = ?,
                    authors = COALESCE(NULLIF(?, ''), authors),
                    year = COALESCE(NULLIF(?, ''), year),
                    venue = COALESCE(NULLIF(?, ''), venue),
                    abstract = COALESCE(NULLIF(?, ''), abstract),
                    page_count = ?,
                    main_figure_path = ?,
                    main_figure_page = ?,
                    main_figure_label = ?,
                    main_figure_caption = ?,
                    main_figure_bbox_json = ?,
                    main_figure_analysis_json = ?,
                    parse_status = ?,
                    parse_mode = ?,
                    parse_progress = ?,
                    parse_error = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (
                    final_title,
                    (meta.get("authors") or "").strip(),
                    str(meta.get("year") or "").strip(),
                    (meta.get("venue") or "").strip(),
                    (meta.get("abstract") or "").strip(),
                    total_pages,
                    main_fig_info["main_figure_path"],
                    main_fig_info["main_figure_page"],
                    main_fig_info["main_figure_label"],
                    main_fig_info["main_figure_caption"],
                    json.dumps(main_fig_info["main_figure_bbox"]),
                    json.dumps(main_fig_info["main_figure_analysis"], ensure_ascii=False),
                    final_status,
                    parse_mode,
                    progress_msg,
                    "; ".join(vlm_errors)[:1000],
                    now_iso(),
                    paper_id,
                ),
            )

        return get_paper_detail(paper_id)

    except Exception as exc:
        with db_session() as conn:
            conn.execute(
                """
                UPDATE papers
                SET parse_status = 'failed',
                    parse_progress = '解析失败，可点击重试',
                    parse_error = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (str(exc)[:1000], now_iso(), paper_id),
            )
        raise


def get_paper_detail(paper_id: int) -> dict[str, Any] | None:
    with db_session() as conn:
        paper = conn.execute("SELECT * FROM papers WHERE id = ?", (paper_id,)).fetchone()
        if not paper:
            return None

        sf = conn.execute(
            "SELECT * FROM paper_structured_fields WHERE paper_id = ?",
            (paper_id,),
        ).fetchone()

        pages = conn.execute(
            """
            SELECT page_num, parse_source, vlm_markdown, layout_blocks_json, figures_tables_json, formulas_json
            FROM paper_pages
            WHERE paper_id = ?
            ORDER BY page_num ASC
            """,
            (paper_id,),
        ).fetchall()

        topics = conn.execute(
            """
            SELECT t.id, t.name
            FROM topic_papers tp
            JOIN topics t ON t.id = tp.topic_id
            WHERE tp.paper_id = ?
            """,
            (paper_id,),
        ).fetchall()

        structured_dict = None
        if sf:
            structured_dict = {
                "research_problem": sf["research_problem"],
                "motivation": sf["motivation"],
                "core_method": sf["core_method"],
                "innovation": sf["innovation"],
                "architecture": sf["architecture"],
                "dataset": sf["dataset"],
                "evaluation": sf["evaluation"],
                "advantages": sf["advantages"],
                "limitations": sf["limitations"],
                "summary_markdown": sf["summary_markdown"],
                "field_evidences": json_loads_safe(sf["field_evidences_json"], {}),
                "extraction_mode": sf["extraction_mode"],
                "updated_at": sf["updated_at"],
            }

        has_main_fig = bool(paper["main_figure_path"] and Path(paper["main_figure_path"]).exists())
        main_figure_dict = (
            {
                "has_main_figure": True,
                "image_url": f"/api/papers/{paper_id}/main-figure",
                "download_url": f"/api/papers/{paper_id}/main-figure?download=true",
                "saved_file_name": Path(paper["main_figure_path"]).name,
                "page_num": paper["main_figure_page"],
                "label": paper["main_figure_label"] or "Main Figure",
                "caption": paper["main_figure_caption"] or "",
                "bbox_1000": json_loads_safe(paper["main_figure_bbox_json"], []),
                "analysis": json_loads_safe(paper["main_figure_analysis_json"], {}),
            }
            if has_main_fig
            else {"has_main_figure": False}
        )

        return {
            "id": int(paper["id"]),
            "folder_id": paper["folder_id"],
            "title": paper["title"],
            "authors": paper["authors"],
            "year": paper["year"],
            "venue": paper["venue"],
            "abstract": paper["abstract"],
            "file_name": paper["file_name"],
            "page_count": int(paper["page_count"]),
            "main_figure": main_figure_dict,
            "parse_status": paper["parse_status"],
            "parse_mode": paper["parse_mode"],
            "parse_progress": paper["parse_progress"],
            "parse_error": paper["parse_error"],
            "created_at": paper["created_at"],
            "updated_at": paper["updated_at"],
            "topics": [{"id": int(t["id"]), "name": t["name"]} for t in topics],
            "structured": structured_dict,
            "pages": [
                {
                    "page_num": int(pg["page_num"]),
                    "image_url": f"/api/papers/{paper_id}/pages/{int(pg['page_num'])}/image",
                    "parse_source": pg["parse_source"],
                    "vlm_markdown": pg["vlm_markdown"],
                    "blocks": json_loads_safe(pg["layout_blocks_json"], []),
                    "figures_tables": json_loads_safe(pg["figures_tables_json"], []),
                    "formulas": json_loads_safe(pg["formulas_json"], []),
                }
                for pg in pages
            ],
        }


def move_paper_to_folder(paper_id: int, target_folder_id: int) -> dict[str, Any]:
    """普通业务接口：将论文移动到另一个研究领域文件夹中。"""
    with db_session() as conn:
        paper = conn.execute("SELECT id, file_hash FROM papers WHERE id = ?", (paper_id,)).fetchone()
        if not paper:
            raise ValueError("论文不存在")
        folder = conn.execute("SELECT id FROM topics WHERE id = ?", (target_folder_id,)).fetchone()
        if not folder:
            raise ValueError("目标文件夹不存在")
        dup = conn.execute(
            "SELECT id FROM papers WHERE folder_id = ? AND file_hash = ? AND id != ?",
            (target_folder_id, paper["file_hash"], paper_id),
        ).fetchone()
        if dup:
            raise ValueError("目标文件夹中已存在相同内容的 PDF 论文")

        conn.execute(
            "UPDATE papers SET folder_id = ?, updated_at = ? WHERE id = ?",
            (target_folder_id, now_iso(), paper_id),
        )
        conn.execute("DELETE FROM topic_papers WHERE paper_id = ?", (paper_id,))
        conn.execute(
            "INSERT INTO topic_papers (topic_id, paper_id, added_at) VALUES (?, ?, ?)",
            (target_folder_id, paper_id, now_iso()),
        )
    return get_paper_detail(paper_id)  # type: ignore[return-value]


def delete_paper_completely(paper_id: int) -> bool:
    """彻底删除论文原文 PDF、单独保存的主图、页面渲染图片、解析块与向量索引。"""
    with db_session() as conn:
        paper = conn.execute(
            "SELECT pdf_path, main_figure_path FROM papers WHERE id = ?",
            (paper_id,),
        ).fetchone()
        if not paper:
            return False
        pdf_path = Path(paper["pdf_path"])
        main_fig_path = Path(paper["main_figure_path"]) if paper["main_figure_path"] else None
        conn.execute("DELETE FROM papers WHERE id = ?", (paper_id,))

    for target_file in [pdf_path, main_fig_path]:
        if target_file and target_file.exists():
            try:
                target_file.unlink()
            except OSError:
                pass

    page_dir = settings.page_img_dir / f"paper_{paper_id}"
    if page_dir.exists():
        shutil.rmtree(page_dir, ignore_errors=True)

    return True
