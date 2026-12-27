import hashlib
import json
import re
import shutil
from collections import Counter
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


_STRONG_SECTION_NAMES = (
    "abstract|references|bibliography|acknowledg(?:e)?ments?|keywords|index terms|"
    "limitations?|appendix|摘要|摘 要|参考文献|致谢|关键词|局限性|附录"
)
_WEAK_SECTION_NAMES = (
    "introduction|background|related works?|methods?|methodology|"
    "experiments?|results?|discussion|conclusions?|"
    "引言|绪论|相关工作|方法|实验|结果|讨论|结论"
)
_SECTION_NAMES = f"{_STRONG_SECTION_NAMES}|{_WEAK_SECTION_NAMES}"
_CAPTION_PATTERN = re.compile(r"^(figure|fig\.|table|tab\.|图|表)\s*\d+\s*[:.：\-—]", re.IGNORECASE)
_COPYRIGHT_FOOTER_PATTERN = re.compile(
    r"(?:proceedings of the|copyright\s+(?:©\s*)?(?:19|20)\d{2}|©\s*(?:19|20)\d{2}|"
    r"\bpmlr\s+\d+|arxiv:\d{4}\.\d+|preprint\.\s*under review)",
    re.IGNORECASE,
)
_LIST_ITEM_VERB_START = re.compile(
    r"^(?:read|identify|write|do\s+not|are\s+all|are\s+the|are\s+there|"
    r"include|explore|add|remove|modify|avoid|encourage|brainstorm|"
    r"detail|develop|restructure|ensure|verify|check|use|keep|make|given)\b",
    re.IGNORECASE,
)
_INCOMPLETE_HEADING_END = re.compile(
    r"(?:,\s*$|\b(?:or|and|the|a|an|in|of|to|for|with|on|at|by|from)\s*$)",
    re.IGNORECASE,
)
_COMPOUND_RIGHT_WORDS = {
    "term", "based", "level", "stage", "step", "turn", "shot", "time", "scale", "range",
    "grain", "grained", "wise", "free", "aware", "driven", "guided", "aligned", "oriented",
    "specific", "agnostic", "augmented", "enhanced", "efficient", "centric", "style", "like",
    "only", "to", "of", "in", "by", "for", "and", "or", "end", "agent", "agents", "task",
    "tasks", "memory", "model", "models", "attention", "context", "horizon", "world", "line",
    "depth", "width", "length", "size", "cost", "rate", "score", "head", "layer", "view",
    "hop", "round", "doc", "text", "code", "set", "box", "way", "fold", "out", "up", "down",
}
_COMPOUND_LEFT_WORDS = {
    "self", "multi", "cross", "long", "short", "high", "low", "fine", "zero", "few",
    "one", "two", "three", "end", "real", "open", "full", "well", "all", "non",
    "llm", "gpt", "rl", "qa", "nl", "step", "task", "token", "rule", "unit", "case",
}


def _clean_block_text(text: str) -> str:
    """还原英文跨行断词连字符并规范化空白，同时保留常见复合词连字符。"""
    def _join_hyphen(match: re.Match[str]) -> str:
        left, right = match.group(1), match.group(2)
        if right.lower() in _COMPOUND_RIGHT_WORDS or (left.lower() in _COMPOUND_LEFT_WORDS and len(right) >= 2):
            return f"{left}-{right}"
        return f"{left}{right}"

    cleaned = re.sub(r"([A-Za-z]{2,})-\s*\n\s*([a-z]{2,})", _join_hyphen, text)
    return re.sub(r"\s+", " ", cleaned).strip()


def _section_name(section: str) -> str:
    return re.sub(r"^(?:\d+(?:\.\d+)*\.?|[IVXLCDM]+\.|[A-Z](?:\.\d+)*\.?)\s+", "", section).strip().lower()


def _heading_text(text: str, size: float, bold: bool, body_size: float) -> str | None:
    text = re.sub(r"\s+", " ", text).strip()
    if re.fullmatch(_STRONG_SECTION_NAMES, text, re.IGNORECASE):
        if size >= body_size * 0.95 and (not text[0].isascii() or text[0].isupper()):
            return text
        return None
    if re.fullmatch(_WEAK_SECTION_NAMES, text, re.IGNORECASE):
        if (bold or size >= body_size * 1.05) and (not text[0].isascii() or text[0].isupper()):
            return text
        return None
    # 支持标准数字编号、罗马数字、以及带/不带句号的附录编号（如 A, A.1, A.2.1）
    numbered = re.match(
        r"^(?:(?:\d{1,2}(?:\.\d{1,2})*\.?|[IVXLCDM]+\.|[A-Z](?:\.\d{1,2})+\.?|[A-Z]\.)\s+|[一二三四五六七八九十]+[、.．])"
        r"([A-Za-z\u4e00-\u9fff].*)$", text,
    )
    if numbered and len(text) <= 120 and not re.search(r"[。;；!?？]|\.\s|[.:：]$", numbered[1]):
        body = numbered[1].strip()
        if _INCOMPLETE_HEADING_END.search(body) or _LIST_ITEM_VERB_START.match(body):
            return None
        if bold or size > body_size * 1.04:
            return text
        # 兼容无加粗同字号但明确属于标准章节名的情形（如纯文本 PDF 中的 "1 Introduction"）
        if re.fullmatch(_SECTION_NAMES, body, re.IGNORECASE) and (not body[0].isascii() or body[0].isupper()):
            return text
        return None
    # 单独兼容 ACL/EMNLP 风格无句号一级附录标题（如 "A Implementation Details"），要求字号明显大于正文且首字母大写
    appendix_single = re.match(r"^([A-Z])\s+([A-Z][A-Za-z0-9\-/,:&\s]{2,80})$", text)
    if (
        appendix_single
        and (size >= body_size * 1.08 or (bold and size >= body_size * 1.02))
        and not re.search(r"[。;；!?？]|\.\s|[.:：]$", appendix_single[2])
        and not _INCOMPLETE_HEADING_END.search(appendix_single[2])
        and not _LIST_ITEM_VERB_START.match(appendix_single[2])
        and len(appendix_single[2].split()) <= 10
    ):
        return text
    return None


def _detect_running_matter(doc: fitz.Document) -> set[str]:
    occurrences: Counter[str] = Counter()
    for page in doc:
        texts = {
            re.sub(r"\s+", " ", b[4]).strip()
            for b in page.get_text("blocks")
            if b[6] == 0 and (b[3] < page.rect.height * 0.1 or b[1] > page.rect.height * 0.9)
        }
        occurrences.update(texts)
    return {text for text, count in occurrences.items() if count >= max(2, len(doc) * 0.5)}


def _infer_column_split(lines: list[dict[str, Any]], width: float) -> float | None:
    body_lines = [line for line in lines if len(line["text"]) >= 25 and line["rect"].width < width * 0.65]
    best_split = None
    best_score = 0
    for step in range(12, 29):
        split = width * step / 40
        left = [line for line in body_lines if line["rect"].x1 < split]
        right = [line for line in body_lines if line["rect"].x0 > split]
        if len(left) < 2 or len(right) < 2:
            continue
        overlap = min(max(l["rect"].y1 for l in left), max(l["rect"].y1 for l in right)) - max(
            min(l["rect"].y0 for l in left), min(l["rect"].y0 for l in right)
        )
        if overlap <= 0:
            continue
        score = min(len(left), len(right)) * 3 + len(left) + len(right)
        if score > best_score:
            best_score = score
            best_split = (max(l["rect"].x1 for l in left) + min(l["rect"].x0 for l in right)) / 2
    return best_split


def _order_layout_items(items: list[dict[str, Any]], split: float | None) -> list[dict[str, Any]]:
    if split is None:
        for item in items:
            item["position"] = "通栏区域"
        return sorted(items, key=lambda item: (round(item["rect"].y0, 1), item["rect"].x0))

    spanning = []
    columns = []
    for item in items:
        rect = item["rect"]
        if rect.x0 < split < rect.x1:
            item["position"] = "通栏区域"
            spanning.append(item)
        else:
            item["position"] = "左栏" if rect.x1 <= split else "右栏"
            columns.append(item)

    def order_band(band: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return sorted(band, key=lambda item: (item["position"] == "右栏", round(item["rect"].y0, 1), item["rect"].x0))

    ordered = []
    # 通栏内容是阅读顺序的分隔带，不能统一移到整页开头或末尾。
    for item in sorted(spanning, key=lambda item: (item["rect"].y0, item["rect"].x0)):
        above = [other for other in columns if other["rect"].y0 < item["rect"].y0]
        ordered.extend(order_band(above))
        columns = [other for other in columns if other["rect"].y0 >= item["rect"].y0]
        ordered.append(item)
    ordered.extend(order_band(columns))
    return ordered


def _find_captioned_tables(page: fitz.Page, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    captions = [
        item for item in items
        if _CAPTION_PATTERN.match(item["text"])
        and re.match(r"^(table|tab\.|表)\s*\d+", item["text"], re.IGNORECASE)
    ]
    if not captions:
        return []
    tables = list(page.find_tables(strategy="text").tables)
    if not tables:
        tables = list(page.find_tables(strategy="lines").tables)
    regions = []
    for caption in captions:
        cap_rect = caption["rect"]
        candidates = []
        for table in tables:
            if not (table.bbox[2] > cap_rect.x0 and table.bbox[0] < cap_rect.x1):
                continue
            gap_below = table.bbox[1] - cap_rect.y1
            gap_above = cap_rect.y0 - table.bbox[3]
            if 0 <= gap_below <= page.rect.height * 0.18:
                candidates.append((gap_below, table))
            elif 0 <= gap_above <= page.rect.height * 0.18:
                candidates.append((gap_above, table))
        if not candidates:
            continue
        _, table = min(candidates, key=lambda pair: pair[0])
        words = sorted(page.get_text("words", clip=fitz.Rect(table.bbox)), key=lambda word: (word[3], word[0]))
        lines: list[list[Any]] = []
        for word in words:
            if lines and abs(word[3] - lines[-1][0][3]) <= 3:
                lines[-1].append(word)
            else:
                lines.append([word])
        text_lines = [" ".join(word[4] for word in sorted(line, key=lambda word: word[0])) for line in lines]
        regions.append({
            "caption": caption,
            "rect": fitz.Rect(table.bbox),
            "rows": table.extract(),
            "text_lines": text_lines,
        })
    return regions


def _is_local_formula(item: dict[str, Any], page_width: float) -> bool:
    text = re.sub(r"\s+", " ", item["text"]).strip()
    if len(text) < 8 or len(text) > 180 or "=" not in text:
        return False
    if re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*\s*=\s*-?\d+(?:\.\d+)?", text):
        return False
    if re.match(r"^\d+:\s+", text) or re.search(
        r"\b(?:for|while|if|then|else|do|return|end\s+for|end\s+if)\b", text, re.IGNORECASE,
    ):
        return False
    return (
        item["rect"].x0 > page_width * 0.22
        and not text.endswith((".", "。", ":"))
        and len(re.findall(r"[A-Za-z]{3,}", text)) <= 8
    )


def _extract_ordered_blocks_pymupdf(
    page: fitz.Page, initial_section: str = "正文", running_matter: set[str] | None = None,
) -> tuple[str, list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """根据行坐标、字体与通栏分隔带恢复阅读顺序，并保留跨页章节和原文坐标。"""
    lines: list[dict[str, Any]] = []
    rotated_lines: list[dict[str, Any]] = []
    font_weights: Counter[float] = Counter()
    raw_blocks = page.get_text("dict", flags=fitz.TEXTFLAGS_DICT & ~fitz.TEXT_PRESERVE_IMAGES)["blocks"]
    for block_id, block in enumerate(raw_blocks):
        if block["type"] != 0:
            continue
        block_text = re.sub(r"\s+", " ", " ".join(
            "".join(span["text"] for span in line["spans"]) for line in block["lines"]
        )).strip()
        if running_matter and block_text in running_matter:
            continue
        for line in block["lines"]:
            spans = [span for span in line["spans"] if span["text"].strip()]
            if not spans:
                continue
            rect = fitz.Rect(line["bbox"])
            text = "".join(span["text"] for span in line["spans"]).strip()
            if abs(line["dir"][1]) > 0.2:
                if rect.x1 >= page.rect.width * 0.12 and rect.x0 <= page.rect.width * 0.88:
                    rotated_lines.append({"content": text, "bbox": list(rect)})
                continue
            if re.fullmatch(r"\d+|[ivxlcdm]+", text, re.IGNORECASE) and (
                rect.y0 > page.rect.height * 0.9 or rect.y1 < page.rect.height * 0.06
            ):
                continue
            size = max(span["size"] for span in spans)
            bold = sum(len(span["text"]) for span in spans if span["flags"] & 16) > len(text) / 2
            lines.append({"text": text, "rect": rect, "size": size, "bold": bold, "block_id": block_id})
            for span in spans:
                font_weights[round(span["size"] * 2) / 2] += len(span["text"])

    body_size = font_weights.most_common(1)[0][0] if font_weights else 10.0
    split = _infer_column_split(lines, page.rect.width)
    merged_lines: list[dict[str, Any]] = []
    for line in lines:
        prev = merged_lines[-1] if merged_lines else None
        # LaTeX 常把同一行的章节编号和标题写成两个 PDF line。
        if prev and prev["block_id"] == line["block_id"] and (
            abs(prev["rect"].y0 - line["rect"].y0) < min(prev["size"], line["size"]) * 0.3
            and 0 <= line["rect"].x0 - prev["rect"].x1 < line["size"] * 4
            and (split is None or not prev["rect"].x1 < split < line["rect"].x0)
            and not _heading_text(prev["text"], prev["size"], prev["bold"], body_size)
        ):
            prev["text"] += " " + line["text"]
            prev["rect"].include_rect(line["rect"])
            prev["bold"] = prev["bold"] or line["bold"]
        else:
            merged_lines.append(dict(line))

    items: list[dict[str, Any]] = []
    for line in merged_lines:
        text = line["text"]
        heading = _heading_text(text, line["size"], line["bold"], body_size)
        if (
            not heading and page.number > 0 and line["bold"] and line["size"] >= body_size * 1.12
            and line["rect"].y0 < page.rect.height * 0.15 and 2 <= len(text.split()) <= 12
            and len(text) <= 100 and not re.search(r"[.:：;；!?。@]", text)
            and not _CAPTION_PATTERN.match(text)
        ):
            heading = text
        inline_section = re.match(
            r"^(abstract|摘要|摘 要|keywords|index terms|关键词)\s*[:：.—–-]\s*(.+)$",
            text, re.IGNORECASE,
        )
        parts = [(heading, text)]
        if inline_section:
            parts = [(inline_section[1], inline_section[1]), (None, inline_section[2])]
        for heading, content in parts:
            rect = line["rect"]
            column = 0 if split is None or rect.x0 < split < rect.x1 else (1 if rect.x1 <= split else 2)
            prev = items[-1] if items else None
            if not heading and prev and prev["heading"] and (
                prev["block_id"] == line["block_id"] and prev["column"] == column
                and abs(prev["size"] - line["size"]) < 0.5
                and (line["bold"] and prev["bold"] or line["size"] > body_size * 1.05)
                and 0 <= rect.y0 - prev["rect"].y1 < line["size"]
                and len(prev["text"]) + len(content) < 120
            ):
                prev["text"] += " " + content
                prev["heading"] = prev["text"]
                prev["rect"].include_rect(rect)
            elif not heading and prev and not prev["heading"] and (
                prev["block_id"] == line["block_id"] and prev["column"] == column
            ):
                prev["text"] += "\n" + content
                prev["rect"].include_rect(rect)
            else:
                items.append({**line, "rect": fitz.Rect(rect), "text": content, "heading": heading, "column": column})

    text_items = _order_layout_items(items, split)
    table_regions = _find_captioned_tables(page, text_items)
    figure_captions = [
        item for item in text_items
        if _CAPTION_PATTERN.match(item["text"])
        and re.match(r"^(figure|fig\.|图)\s*\d+", item["text"], re.IGNORECASE)
    ]
    image_rects = [fitz.Rect(info["bbox"]) for info in page.get_image_info()] if figure_captions else []
    figure_label_items = [
        item for item in text_items
        if len(item["text"]) <= 100 and not _CAPTION_PATTERN.match(item["text"])
        and any(
            rect.y0 - 25 <= item["rect"].y0 <= item["rect"].y1 <= rect.y1 + 5
            and item["rect"].x1 > rect.x0 and item["rect"].x0 < rect.x1
            and any(0 <= caption["rect"].y0 - rect.y1 <= 80 for caption in figure_captions)
            for rect in image_rects
        )
    ]
    figure_label_ids = {id(item) for item in figure_label_items}
    for region in table_regions:
        rect = region["rect"]
        expanded = fitz.Rect(rect.x0 - 4, rect.y0 - 6, rect.x1 + 4, rect.y1 + 4)
        region["items"] = [
            item for item in text_items
            if item is not region["caption"]
            and expanded.contains(fitz.Point((item["rect"].x0 + item["rect"].x1) / 2,
                                             (item["rect"].y0 + item["rect"].y1) / 2))
        ]
    table_item_ids = {id(item) for region in table_regions for item in region["items"]}

    # 若无编号弱标题（如表头里的 "Method" / "Result"）同一水平线上并排存在其他文本项，视为表格列头而非正文章节标题
    for item in text_items:
        if not item["heading"] or not re.fullmatch(_WEAK_SECTION_NAMES, item["heading"], re.IGNORECASE):
            continue
        has_horizontal_peer = any(
            other is not item
            and abs(other["rect"].y0 - item["rect"].y0) <= max(item["size"] * 0.5, 4.5)
            and (other["rect"].x0 >= item["rect"].x1 - 2 or other["rect"].x1 <= item["rect"].x0 + 2)
            and (split is None or other["column"] == item["column"] or item["column"] == 0)
            for other in text_items
        )
        if has_horizontal_peer:
            item["heading"] = None

    blocks: list[dict[str, Any]] = []
    figures_tables: list[dict[str, Any]] = []
    formulas: list[dict[str, Any]] = []
    current_section = "前置信息" if page.number == 0 and initial_section == "正文" else initial_section
    md_lines: list[str] = []

    consumed_formula_items: set[int] = set()
    for item_index, item in enumerate(text_items):
        if id(item) in table_item_ids or id(item) in consumed_formula_items or id(item) in figure_label_ids:
            continue
        txt, pos_label = item["text"], item["position"]
        compact = _clean_block_text(txt)
        block_start = len(blocks)
        is_copyright_footer = (
            item["rect"].y0 > page.rect.height * 0.80 and bool(_COPYRIGHT_FOOTER_PATTERN.search(compact))
        )
        is_footnote = is_copyright_footer or (
            item["rect"].y0 > page.rect.height * 0.65 and item["size"] < body_size * 0.94 and (
                re.match(r"^[∗*†‡]|\d+\s*[A-Z]", compact) or item["rect"].y0 > page.rect.height * 0.88
            )
        )
        if is_footnote:
            blocks.append({"block_type": "footnote", "section": "脚注", "position": pos_label, "content": compact})
            md_lines.append(compact)
        elif item["heading"]:
            current_section = compact
            blocks.append(
                {
                    "block_type": "heading",
                    "section": current_section,
                    "position": pos_label,
                    "content": compact,
                }
            )
            md_lines.append(f"## {compact}")
        elif _CAPTION_PATTERN.match(compact):
            is_table = compact.lower().startswith(("table", "tab.", "表"))
            label_match = re.match(r"^((?:figure|fig\.|table|tab\.|图|表)\s*\d+)", compact, re.IGNORECASE)
            label = label_match.group(1) if label_match else ("Table" if is_table else "Figure")
            entry: dict[str, Any] = {
                    "label": label,
                    "kind": "table" if is_table else "figure",
                    "position": pos_label,
                    "caption": compact,
                    "summary": compact,
                }
            region = next((region for region in table_regions if region["caption"] is item), None)
            content = compact
            if region:
                entry["rows"] = region["rows"]
                entry["text_lines"] = region["text_lines"]
                entry["bbox"] = list(region["rect"])
                entry["extraction_status"] = "needs_review"
                content += "\n[表格按坐标提取的行文字；列、合并单元格和数学符号须核对原页]\n"
                content += "\n".join(region["text_lines"])
            elif is_table:
                entry["extraction_status"] = "caption_only"
            figures_tables.append(entry)
            blocks.append(
                {
                    "block_type": "table" if is_table else "figure",
                    "section": "图表（章节待确认）",
                    "position": pos_label,
                    "content": content,
                    "element_label": label,
                    "nearby_section": current_section,
                }
            )
            md_lines.append(f"> [{label}] {content}")
        elif _is_local_formula(item, page.rect.width):
            rect = fitz.Rect(item["rect"])
            fragments = [compact]
            for other in text_items[item_index + 1:]:
                other_rect = other["rect"]
                if other_rect.y0 > rect.y1 + item["size"] * 0.5:
                    break
                if (
                    not other["heading"] and id(other) not in table_item_ids
                    and "=" not in other["text"]
                    and other_rect.y1 >= rect.y0 - item["size"] * 0.5
                    and other_rect.x0 <= rect.x1 + item["size"] * 1.5
                    and other_rect.x1 >= rect.x0 - item["size"] * 0.5
                    and other_rect.height < item["size"] * 3
                ):
                    fragments.append(re.sub(r"\s+", " ", other["text"]).strip())
                    rect.include_rect(other_rect)
                    consumed_formula_items.add(id(other))
            raw_formula = " ".join(fragments)
            formulas.append({
                "latex": "",
                "raw_text": raw_formula,
                "section": current_section,
                "bbox": list(rect),
                "status": "needs_review",
                "meaning": f"位于「{current_section}」，PDF 文字层未可靠还原公式，请核对原页",
            })
            blocks.append(
                {
                    "block_type": "formula",
                    "section": current_section,
                    "position": pos_label,
                    "content": f"[公式文字片段，须核对原页] {raw_formula}",
                    "bbox": list(rect),
                }
            )
            md_lines.append(f"> [公式文字片段，须核对原页] {raw_formula}")
        elif page.number == 0 and current_section == "前置信息" and (
            item["size"] > body_size * 1.3 and item["rect"].y0 < page.rect.height * 0.45
        ):
            blocks.append({"block_type": "title", "section": current_section, "position": pos_label, "content": compact})
            md_lines.append(f"# {compact}")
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
        for block in blocks[block_start:]:
            block.setdefault("bbox", list(item["rect"]))

    for line in rotated_lines:
        blocks.append({
            "block_type": "rotated_text", "section": "旋转文字（未纳入正文）",
            "position": "旋转文字", **line,
        })
    for item in figure_label_items:
        blocks.append({
            "block_type": "figure_text", "section": "图中文字（未纳入正文）", "position": item["position"],
            "content": re.sub(r"\s+", " ", item["text"]).strip(), "bbox": list(item["rect"]),
        })
    if len(figures_tables) == 1 and figures_tables[0]["kind"] == "figure" and rotated_lines:
        figures_tables[0]["rotated_text"] = rotated_lines
    if len(figures_tables) == 1 and figures_tables[0]["kind"] == "figure" and figure_label_items:
        figures_tables[0]["figure_text"] = [
            {"content": re.sub(r"\s+", " ", item["text"]).strip(), "bbox": list(item["rect"])}
            for item in figure_label_items
        ]

    return "\n\n".join(md_lines), blocks, figures_tables, formulas


def _extract_abstract(pages_data: list[dict[str, Any]]) -> str:
    paragraphs = [
        block["content"].strip()
        for page in pages_data
        for block in page.get("blocks", [])
        if _section_name(block.get("section") or "") in {"abstract", "摘要", "摘 要"}
        and block.get("block_type") == "paragraph"
        and block.get("content", "").strip()
    ]
    return "\n\n".join(paragraphs)


def _annotate_section_paths(pages_data: list[dict[str, Any]]) -> None:
    hierarchy: list[str] = []
    for page in pages_data:
        for block in page.get("blocks", []):
            section = block.get("section") or "正文"
            if block.get("block_type") in {"footnote", "title", "rotated_text", "figure_text", "figure", "table"}:
                block["section_path"] = [section]
                continue
            number = re.match(r"^(\d+(?:\.\d+)*|[A-Z](?:\.\d+)*)\.?\s+", section)
            if number:
                prefix = number[1]
                hierarchy = [
                    parent for parent in hierarchy
                    if (match := re.match(r"^(\d+(?:\.\d+)*|[A-Z](?:\.\d+)*)\.?\s+", parent))
                    and prefix.startswith(match[1] + ".")
                ]
                hierarchy.append(section)
            else:
                hierarchy = [section]
            block["section_path"] = list(hierarchy) if hierarchy and hierarchy[-1] == section else [section]


def _associate_local_figures_and_tables(pages_data: list[dict[str, Any]]) -> None:
    references: dict[str, Counter[str]] = {}
    reference_pages: dict[tuple[str, str], set[int]] = {}
    section_paths: dict[str, list[str]] = {}
    for page in pages_data:
        for block in page.get("blocks", []):
            if block.get("block_type") != "paragraph":
                continue
            section = block.get("section") or ""
            section_paths[section] = block.get("section_path") or [section]
            if _section_name(section) in {"references", "bibliography", "参考文献", "前置信息"}:
                continue
            for match in re.finditer(r"\b(figures?|fig\.|tables?|tab\.)\s*(\d+)\b", block.get("content") or "", re.IGNORECASE):
                kind = "table" if match[1].lower().startswith("tab") else "figure"
                label = f"{kind} {match[2]}"
                references.setdefault(label, Counter())[section] += 1
                reference_pages.setdefault((label, section), set()).add(int(page["page_num"]))

    for page in pages_data:
        for block in page.get("blocks", []):
            if block.get("block_type") not in {"figure", "table"}:
                continue
            if not block.get("element_label"):
                continue
            label = str(block.get("element_label") or "").lower()
            label = re.sub(r"^fig\.", "figure", label)
            label = re.sub(r"^tab\.", "table", label)
            label = re.sub(r"\s+", " ", label).strip()
            counts = references.get(label, Counter()).most_common()
            page_num = int(page["page_num"])
            same_page_refs = [
                (sec_name, cnt) for sec_name, cnt in counts
                if page_num in reference_pages.get((label, sec_name), set())
            ]
            def _is_appendix_sec(name: str) -> bool:
                return bool(re.match(r"^(?:[A-Z](?:\.\d+)*\.?\s+|appendix\b|附录)", name or "", re.IGNORECASE))

            section = "图表（章节待确认）"
            status = "uncertain"
            if (
                len(same_page_refs) == 1
                and counts
                and _is_appendix_sec(counts[0][0])
                and not _is_appendix_sec(same_page_refs[0][0])
            ):
                section = same_page_refs[0][0]
                status = "referenced"
            elif counts and counts[0][1] >= 2 and (len(counts) == 1 or counts[0][1] > counts[1][1]):
                section = counts[0][0]
                status = "referenced"
            elif len(counts) == 1 and same_page_refs:
                section = counts[0][0]
                status = "referenced"
            elif len(counts) > 1 and same_page_refs:
                paths = [section_paths.get(name, [name]) for name, _ in counts]
                common = []
                for names in zip(*paths):
                    if len(set(names)) != 1:
                        break
                    common.append(names[0])
                if len(common) >= 2:
                    section = common[-1]
                    section_paths[section] = common
                    status = "referenced_ancestor"
            elif not counts and re.search(
                r"appendix|supplement|visuali[sz]ations?|附录", block.get("nearby_section") or "", re.IGNORECASE,
            ):
                section = block["nearby_section"]
                status = "contextual"
            block["section"] = section
            block["section_path"] = section_paths.get(section, [section])
            for entry in page.get("figures_tables", []):
                if entry.get("label") == block.get("element_label"):
                    entry["section"] = section
                    entry["section_status"] = status


_VENUE_PATTERNS: list[tuple[str, str]] = [
    ("EMNLP", r"\b(?:Conference on Empirical Methods in Natural Language Processing|EMNLP)\b"),
    ("ACL", r"\b(?:Annual Meeting of the Association for Computational Linguistics|\bACL\b)\b"),
    ("NAACL", r"\b(?:North American Chapter of the Association for Computational Linguistics|NAACL)\b"),
    ("NeurIPS", r"\b(?:Advances in Neural Information Processing Systems|NeurIPS|NIPS)\b"),
    ("ICLR", r"\b(?:International Conference on Learning Representations|ICLR)\b"),
    ("ICML", r"\b(?:International Conference on Machine Learning|ICML)\b"),
    ("CVPR", r"\b(?:Computer Vision and Pattern Recognition|CVPR)\b"),
    ("ICCV", r"\b(?:International Conference on Computer Vision|ICCV)\b"),
    ("ECCV", r"\b(?:European Conference on Computer Vision|ECCV)\b"),
    ("AAAI", r"\b(?:AAAI Conference on Artificial Intelligence|\bAAAI\b)\b"),
    ("IJCAI", r"\b(?:International Joint Conference on Artificial Intelligence|IJCAI)\b"),
    ("KDD", r"\b(?:Knowledge Discovery and Data Mining|\bKDD\b)\b"),
    ("WWW", r"\b(?:The Web Conference|\bWWW\b)\b"),
    ("SIGIR", r"\bSIGIR\b"),
    ("OSDI", r"\bOSDI\b"),
    ("SOSP", r"\bSOSP\b"),
    ("MLSys", r"\bMLSys\b"),
    ("NSDI", r"\bNSDI\b"),
    ("arXiv", r"\barXiv:\s*\d{4}\.\d{4,5}\b"),
]


def _publication_year(pages_data: list[dict[str, Any]]) -> str:
    if not pages_data:
        return ""
    candidates: list[str] = []
    raw_head = (pages_data[0].get("raw_pdf_text") or "")[:900]
    if raw_head:
        candidates.append(raw_head)
    for block in pages_data[0].get("blocks", []):
        if block.get("section") in {"前置信息", "脚注"}:
            candidates.append(block.get("content") or "")

    for text in candidates:
        if re.search(
            r"\b(conference|proceedings|journal|published|copyright|pmlr|arxiv|preprint)\b|"
            r"©\s*(?:19|20)\d{2}|association for computational linguistics|会议|期刊|出版",
            text,
            re.IGNORECASE,
        ):
            # 优先匹配紧跟在会议/版权/日期处的年份
            m_copy = re.search(r"(?:©|proceedings\s+of\s+the\s+|,\s*)(19\d{2}|20\d{2})(?!\d)", text, re.IGNORECASE)
            if m_copy:
                return m_copy.group(1)
            years = re.findall(r"(?<!\d)(?:19|20)\d{2}(?!\d)", text)
            if years:
                return years[0]
    return ""


def _publication_venue(pages_data: list[dict[str, Any]]) -> str:
    if not pages_data:
        return ""
    chunks = [(pages_data[0].get("raw_pdf_text") or "")[:1000]]
    for block in pages_data[0].get("blocks", []):
        if block.get("section") in {"前置信息", "脚注"}:
            chunks.append(block.get("content") or "")
    header_text = "\n".join(chunks)
    for venue_name, pattern in _VENUE_PATTERNS:
        if re.search(pattern, header_text, re.IGNORECASE):
            return venue_name
    return ""


def _extract_front_matter_authors(pages_data: list[dict[str, Any]]) -> str:
    """从首页标题之后、Abstract 之前的前置信息中提取作者行，排除机构、邮箱和会议说明。"""
    if not pages_data:
        return ""
    first_blocks = pages_data[0].get("blocks", [])
    seen_title = False
    author_candidates: list[str] = []
    affiliation_re = re.compile(
        r"@|https?://|github\.com|university|institute|laboratory|college|school of|department|"
        r"academy|group|research|corp\.?|inc\.?|google|alibaba|microsoft|meta|tencent|bytedance|"
        r"proceedings|conference|journal|copyright|corresponding|equal contribution|work done|"
        r"preprint|arxiv|permission|provided proper|©",
        re.IGNORECASE,
    )
    for b in first_blocks:
        btype = b.get("block_type")
        sec = b.get("section") or ""
        if btype == "title":
            seen_title = True
            continue
        if _section_name(sec) in {"abstract", "摘要", "摘 要", "introduction", "引言"}:
            break
        if not seen_title or sec != "前置信息" or btype != "paragraph":
            continue
        txt = (b.get("content") or "").strip()
        if not txt or len(txt) > 260 or affiliation_re.search(txt):
            continue
        # 清理紧跟在姓名后的上标编号与星号/剑号，同时保留分隔作者的逗号
        cleaned = re.sub(r"(?<=[^\W\d_])[∗*†‡§]*\d+(?:,\d+)*(?:,[∗*†‡§]+)?", "", txt)
        cleaned = re.sub(r"[∗*†‡§]+", "", cleaned)
        cleaned = re.sub(r"\s*,\s*", ", ", cleaned)
        cleaned = re.sub(r"\s+", " ", cleaned).strip(" ,;")
        if re.search(r"[^\W\d_][^\W\d_]+(?:\s+[A-Z]\.?)?\s+[^\W\d_][^\W\d_]+", cleaned) and not any(
            ch.isdigit() for ch in cleaned
        ):
            author_candidates.append(cleaned)
            if len(author_candidates) >= 12:
                break
    return ", ".join(author_candidates)[:320]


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
            section = " > ".join(blk.get("section_path") or [blk.get("section") or ""]).strip()
            if (
                content and len(content) >= 15 and blk.get("block_type") == "paragraph"
                and _section_name(blk.get("section") or "") not in {
                    "前置信息", "references", "bibliography", "参考文献", "致谢",
                }
            ):
                all_blocks.append((pno, section, content))

    used_quotes: set[str] = set()

    def find_best_evidence(
        keywords: list[str], section_hints: list[str], default_missing: str = "未报告",
        require: str = "", exclude: str = "", context: bool = False,
        only_sections: list[str] | None = None, bonus_pattern: str = "",
        allow_without_keyword: bool = False,
    ) -> tuple[str, dict[str, Any]]:
        candidates = []
        for pno, sec, paragraph in all_blocks:
            sec_low = sec.lower()
            if only_sections and not any(h in sec_low for h in only_sections):
                continue
            sentences = re.split(r"(?<=[.!?。！？])\s+(?=[A-Z\u4e00-\u9fff])", paragraph)
            for sentence_index, content in enumerate(sentences):
                content = content.strip()
                if len(content) < 25 or content.count("•") >= 2:
                    continue
                if content[0].isascii() and content[0].islower():
                    continue
                if _INCOMPLETE_HEADING_END.search(content):
                    continue
                cnt_low = content.lower()
                if require and not re.search(require, cnt_low, re.IGNORECASE):
                    continue
                if exclude and re.search(exclude, cnt_low, re.IGNORECASE):
                    continue
                hits = sum(
                    bool(re.search(r"\b" + re.escape(k) + r"\b", cnt_low))
                    if k.isascii() else k in cnt_low
                    for k in keywords
                )
                # 章节仅作为排序先验，不能因出现在 Conclusion 就认定为局限性。
                if hits or (allow_without_keyword and len(content) >= 40):
                    score = min(hits, 3) + 4 * any(h in sec_low for h in section_hints)
                    if bonus_pattern and re.search(bonus_pattern, content, re.IGNORECASE):
                        score += 2
                    if re.search(r"\b(propose|proposed|present|introduce|first)\b", cnt_low):
                        score += 1
                    if content[:120] in used_quotes:
                        score -= 3
                    if context and len(content) < 80 and sentence_index:
                        content = sentences[sentence_index - 1] + " " + content
                    candidates.append((score, pno, sec, content))
        if candidates:
            _, pno, sec, content = max(candidates, key=lambda candidate: candidate[0])
            used_quotes.add(content[:120])
            return content[:360], {
                "status": "extracted",
                "page": pno,
                "section": sec or "正文",
                "quote": content[:220],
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
        title_parts: list[str] = []
        for b in first_blocks:
            txt = (b.get("content") or "").strip()
            if b.get("block_type") == "title" and txt:
                title_parts.append(txt)
            elif title_parts:
                break
        joined_title = " ".join(title_parts).strip()
        if 8 <= len(joined_title) <= 260:
            # 若 PDF metadata 已有更完整且前缀一致的标题，优先保留完整标题
            fb_clean = re.sub(r"\s+", " ", (fallback_title or "")).strip()
            if fb_clean and len(fb_clean) > len(joined_title) and fb_clean.lower().startswith(joined_title.lower()[:30]):
                detected_title = fb_clean
            else:
                detected_title = joined_title

    abstract_val = _extract_abstract(pages_data)
    boilerplate_eval_exclude = (
        r"in this section,\s*we\s+evaluate|to answer the following research questions|"
        r"we conduct experiments to|summarizes the correspondence"
    )
    prior_limit_exclude = (
        r"(?:address(?:es|ing)?|overcome(?:s|ing)?|mitigate(?:s|ing)?|beyond)\s+(?:these\s+|the\s+)?limitations?|"
        r"face(?:s)?\s+fundamental\s+limitations?|these\s+limitations?\s+point\s+to"
    )
    has_dedicated_limitation_section = any(
        any(h in sec.lower() for h in ("limitation", "局限")) for _, sec, _ in all_blocks
    )

    problem_val, problem_ev = find_best_evidence(
        ["problem", "challenge", "task", "aim to", "sequence modeling", "transduction", "研究问题", "挑战", "针对", "address"],
        ["introduction", "引言", "abstract", "摘要"],
        "未提取",
        exclude=r"\b(bleu|accuracy|score|outperform|achieves?|improving over|f1)\b",
    )
    motivation_val, motivation_ev = find_best_evidence(
        ["existing", "lack", "suffer from", "sequential", "precludes", "constraint", "然而", "现有方法", "不足", "痛点"],
        ["introduction", "related", "引言", "背景"],
        "未提取",
        context=True,
    )
    method_val, method_ev = find_best_evidence(
        ["propose", "method", "algorithm", "mechanism", "update", "提出", "算法", "机制", "方法"],
        ["introduction", "abstract", "引言", "摘要"],
        "未提取",
        require=r"\b(propose|proposed|present|introduce)\b|提出",
    )
    innovation_val, innovation_ev = find_best_evidence(
        ["contribution", "novel", "innovation", "designing", "unify", "主要贡献", "创新"],
        ["introduction", "引言"],
        "未提取",
        exclude=r"^however,\s+in\s+reality",
    )
    arch_val, arch_ev = find_best_evidence(
        ["architecture", "framework", "figure 1", "module", "pipeline", "架构", "框架", "模块"],
        ["architecture", "framework", "method", "模型", "架构"],
        "未提取",
    )
    dataset_val, dataset_ev = find_best_evidence(
        ["dataset", "datasets", "benchmark", "benchmarks", "corpus", "evaluated on", "evaluate on", "数据集", "基准"],
        ["experiment", "dataset", "setup", "evaluation", "task", "实验"],
        "未报告",
        exclude=boilerplate_eval_exclude,
        bonus_pattern=r"\b(?:WMT|HotpotQA|LoCoMo|LongMemEval|MultiAgentBench|MMLU|GSM8K|WebArena|ALFWorld|QA|Bench)\b|\d+\s*(?:million|thousand|benchmarks?|tasks?|datasets?|sentence pairs)",
    )
    eval_val, eval_ev = find_best_evidence(
        ["outperform", "outperforms", "accuracy", "f1", "exact match", "bleu", "metric", "points", "table 1", "table 2", "实验结果", "指标"],
        ["result", "experiment", "evaluation", "abstract", "结果", "实验"],
        "未报告",
        exclude=boilerplate_eval_exclude,
        bonus_pattern=r"\d+(?:\.\d+)?\s*(?:%|bleu|f1|em|points?|×|x)\b",
    )
    adv_val, adv_ev = find_best_evidence(
        ["outperform", "efficient", "fast", "reduce", "superior", "优势", "优于", "提升", "降低"],
        ["result", "analysis", "experiment", "abstract", "实验"],
        "未提取",
        exclude=boilerplate_eval_exclude,
    )
    if has_dedicated_limitation_section:
        limit_val, limit_ev = find_best_evidence(
            ["limitation", "limitations", "however", "remain", "cost", "overhead", "challenge", "局限", "不足"],
            ["limitation", "局限"],
            "未报告",
            only_sections=["limitation", "局限"],
            exclude=prior_limit_exclude,
            allow_without_keyword=True,
        )
    else:
        limit_val, limit_ev = find_best_evidence(
            ["limitation", "limitations", "drawback", "局限"],
            ["limitation", "discussion", "conclusion", "局限", "结论"],
            "未报告",
            only_sections=["limitation", "discussion", "conclusion", "局限", "讨论", "结论"],
            exclude=prior_limit_exclude,
        )

    year_str = _publication_year(pages_data)
    venue_str = _publication_venue(pages_data)
    authors_str = _extract_front_matter_authors(pages_data)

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
            "authors": authors_str,
            "year": year_str,
            "venue": venue_str,
            "abstract": abstract_val,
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
            if btype in {"rotated_text", "figure_text"}:
                continue
            sec = " > ".join(blk.get("section_path") or [blk.get("section") or buf_section or "正文"]).strip()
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

            if buf_texts and (sec != buf_section or buf_len + len(content) > max_chars):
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

    # 若前几页没有标准 Figure 1 文字题注，但首页/次页有大尺寸嵌入主图，也作为保底候选并尝试关联同页 Figure 图注
    if not candidates:
        fig_cap_re = re.compile(r"((?:Figure|Fig\.?)\s*(\d+)\s*[:.\-—][^\n]{8,320})", re.IGNORECASE)
        for idx in range(min(len(doc), 3)):
            page = doc[idx]
            big_imgs = [r for r in _collect_page_visual_elements(page) if r.width > 160 and r.height > 100]
            if big_imgs:
                union_r = fitz.Rect(big_imgs[0])
                for r in big_imgs[1:]:
                    union_r.include_rect(r)
                page_txt = re.sub(r"\s+", " ", page.get_text("text") or "").strip()
                m_cap = fig_cap_re.search(page_txt)
                fig_label = f"Figure {m_cap.group(2)}" if m_cap else "Main Figure"
                fig_caption = m_cap.group(1)[:320] if m_cap else f"第 {idx + 1} 页核心插图"
                candidates.append(
                    {
                        "page_num": idx + 1,
                        "label": fig_label,
                        "caption": fig_caption,
                        "rect": union_r,
                        "bbox_1000": _rect_to_bbox1000(union_r, page.rect),
                        "score": 55,
                        "initial_summary": fig_caption,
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


def analyze_main_figure_on_demand(paper_id: int, force: bool = False) -> dict[str, Any]:
    """
    按需 VLM 主图深度导读：仅在用户点击「AI 解读主图」时才调用视觉模型解读 `paper_{id}_main.png`，
    结果持久化缓存在 `papers.main_figure_analysis_json`，避免上传入库阶段白耗时间。
    """
    with db_session() as conn:
        row = conn.execute(
            """
            SELECT id, title, main_figure_path, main_figure_page, main_figure_label,
                   main_figure_caption, main_figure_analysis_json
            FROM papers WHERE id = ?
            """,
            (paper_id,),
        ).fetchone()
    if not row:
        raise ValueError("论文不存在")
    fig_path_str = row["main_figure_path"] or ""
    if not fig_path_str or not Path(fig_path_str).exists():
        raise ValueError("该论文尚未提取核心主图")

    existing = json_loads_safe(row["main_figure_analysis_json"], {})
    if not force and isinstance(existing, dict) and existing.get("data_flow"):
        return {"cached": True, "paper": get_paper_detail(paper_id)}

    if not ai_client.is_configured:
        raise ValueError("请先配置个人 API Key 后再使用 AI 主图深度导读")

    caption = row["main_figure_caption"] or ""
    prompt = (
        f"请深度解读论文《{row['title']}》的核心主图（{row['main_figure_label'] or 'Main Figure'}，第 {row['main_figure_page'] or 1} 页）。\n"
        f"原始图注：{caption[:400]}\n\n"
        "请严格返回如下 JSON：\n"
        "{\n"
        '  "overview": "2~3 句话概括整张图展示的核心框架或核心发现",\n'
        '  "data_flow": "清晰描述输入 → 核心模块处理 → 输出的数据/信息流向",\n'
        '  "key_modules": [{"name": "模块名", "role": "该模块在图中的具体作用"}],\n'
        '  "reading_guide": "建议读者按什么顺序看懂这张图（1~2 句话）"\n'
        "}"
    )
    raw = ai_client.call_vlm_with_image(
        prompt=prompt,
        image_path_or_url=fig_path_str,
        system_prompt=build_system_prompt("学术论文主图视觉精读助手"),
    )
    parsed = parse_json_from_text(raw, default=None)
    if isinstance(parsed, dict) and (parsed.get("overview") or parsed.get("data_flow")):
        analysis_obj = {
            "overview": str(parsed.get("overview") or existing.get("overview") or ""),
            "data_flow": str(parsed.get("data_flow") or ""),
            "key_modules": parsed.get("key_modules") if isinstance(parsed.get("key_modules"), list) else [],
            "reading_guide": str(parsed.get("reading_guide") or existing.get("reading_guide") or ""),
            "vlm_model": settings.get_effective_vlm_model(),
        }
    else:
        analysis_obj = {
            **existing,
            "overview": raw[:800] if raw else existing.get("overview", ""),
            "vlm_model": settings.get_effective_vlm_model(),
        }

    with db_session() as conn:
        conn.execute(
            "UPDATE papers SET main_figure_analysis_json = ?, updated_at = ? WHERE id = ?",
            (json.dumps(analysis_obj, ensure_ascii=False), now_iso(), paper_id),
        )
    return {"cached": False, "paper": get_paper_detail(paper_id)}


def ensure_page_vlm_parsed(paper_id: int, page_num: int) -> dict[str, Any] | None:
    """
    问答阶段按需 VLM 睁眼看图：当用户明确询问某张表格/图表/公式所在页时，
    若该页尚未经过 VLM 精读，当场调一次 VLM 提取标准表格 Markdown 与 LaTeX 公式并永久缓存。
    """
    with db_session() as conn:
        row = conn.execute(
            """
            SELECT page_num, image_path, raw_pdf_text, vlm_markdown,
                   figures_tables_json, formulas_json, parse_source
            FROM paper_pages
            WHERE paper_id = ? AND page_num = ?
            """,
            (paper_id, page_num),
        ).fetchone()
    if not row:
        return None

    src = str(row["parse_source"] or "")
    if src.startswith("vlm"):
        return {
            "page_num": int(row["page_num"]),
            "vlm_markdown": row["vlm_markdown"] or "",
            "figures_tables": json_loads_safe(row["figures_tables_json"], []),
            "formulas": json_loads_safe(row["formulas_json"], []),
            "cached": True,
        }

    img_path = row["image_path"] or ""
    if not ai_client.is_configured or not img_path or not Path(img_path).exists():
        return None

    try:
        hint = (row["vlm_markdown"] or row["raw_pdf_text"] or "")[:3500]
        prompt = _INTERNAL_VLM_PAGE_OCR_INSTRUCTION.replace("[[RAW_TEXT_HINT]]", hint)
        vlm_raw = ai_client.call_vlm_with_image(
            prompt=prompt,
            image_path_or_url=img_path,
            system_prompt=build_system_prompt(),
        )
        parsed_vlm = parse_json_from_text(vlm_raw, default=None)
        next_md = row["vlm_markdown"] or ""
        next_ft = json_loads_safe(row["figures_tables_json"], [])
        next_fm = json_loads_safe(row["formulas_json"], [])
        if isinstance(parsed_vlm, dict):
            next_md = parsed_vlm.get("ordered_markdown") or next_md
            if parsed_vlm.get("figures_tables"):
                next_ft = parsed_vlm["figures_tables"]
            if parsed_vlm.get("formulas"):
                next_fm = parsed_vlm["formulas"]
        elif vlm_raw:
            next_md = vlm_raw

        new_source = f"vlm_ondemand:{settings.get_effective_vlm_model()}"
        with db_session() as conn:
            conn.execute(
                """
                UPDATE paper_pages
                SET vlm_markdown = ?, figures_tables_json = ?, formulas_json = ?, parse_source = ?
                WHERE paper_id = ? AND page_num = ?
                """,
                (
                    next_md,
                    json.dumps(next_ft, ensure_ascii=False),
                    json.dumps(next_fm, ensure_ascii=False),
                    new_source,
                    paper_id,
                    page_num,
                ),
            )
        return {
            "page_num": page_num,
            "vlm_markdown": next_md,
            "figures_tables": next_ft,
            "formulas": next_fm,
            "cached": False,
        }
    except Exception:
        return None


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


def _select_key_vlm_pages(
    pages_data: list[dict[str, Any]],
    doc: fitz.Document,
    limit: int = 3,
) -> list[int]:
    """
    按需精选全篇最值得 VLM 视觉精读的最多 `limit` 个关键页（兼顾深度与速度）：
    1. 核心主图所在页（架构图/流程总览页）；
    2. 主实验结果大表格所在页（Table 1 / Table 2 / Main Results）；
    3. 核心方法公式密集页（Method 章节含公式或架构图页）。
    """
    if limit <= 0 or not pages_data:
        return []

    selected: list[int] = []

    # 1. 核心主图候选页
    fig_cands = _detect_pymupdf_main_figure_candidates(doc)
    if fig_cands:
        top_fig_page = int(fig_cands[0]["page_num"])
        if top_fig_page not in selected:
            selected.append(top_fig_page)

    # 2. 主实验大表格页
    best_table_page: tuple[int, int] | None = None
    for p in pages_data:
        pno = int(p["page_num"])
        if pno in selected:
            continue
        raw = p.get("raw_pdf_text") or ""
        score = 0
        if re.search(r"\bTable\s*[12]\s*[:.]", raw, re.IGNORECASE):
            score += 40
        elif re.search(r"\bTable\s*\d+\s*[:.]", raw, re.IGNORECASE):
            score += 20
        if re.search(r"\b(main results|overall performance|comparison with baselines|ablation)\b", raw, re.IGNORECASE):
            score += 25
        if score > 0 and (best_table_page is None or score > best_table_page[1]):
            best_table_page = (pno, score)
    if best_table_page and len(selected) < limit:
        selected.append(best_table_page[0])

    # 3. 核心方法/公式密集页
    best_formula_page: tuple[int, int] | None = None
    for p in pages_data:
        pno = int(p["page_num"])
        if pno in selected:
            continue
        raw = p.get("raw_pdf_text") or ""
        if re.search(r"(?:^|\n)\s*(?:references|bibliography|appendix)\b", raw[:300], re.IGNORECASE):
            continue
        f_count = len(p.get("formulas") or [])
        eq_hits = len(re.findall(r"\(\d+\)|∑|∏|∈|∀|θ|π|∇|argmin|argmax|softmax|log\s", raw))
        score = f_count * 12 + min(eq_hits, 20) * 2
        if re.search(r"\b(method|methodology|algorithm|formulation|objective|training)\b", raw, re.IGNORECASE):
            score += 15
        if score >= 25 and (best_formula_page is None or score > best_formula_page[1]):
            best_formula_page = (pno, score)
    if best_formula_page and len(selected) < limit:
        selected.append(best_formula_page[0])

    return selected[:limit]


def run_paper_parsing_pipeline(paper_id: int) -> dict[str, Any]:
    """
    执行完整的多模态论文解析流水线：
    Step 1: PyMuPDF 逐页渲染 PNG 图像 + 双栏底层文本排序提取
    Step 2: 本地坐标/字体版面分析；配置 Key 且 MAX_VLM_PAGES_PER_PAPER > 0 时再调用 VLM 增强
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
    local_pages_data: list[dict[str, Any]] = []

    try:
        if not pdf_path.exists():
            raise FileNotFoundError(f"PDF 原文件不存在: {pdf_path}")

        doc = fitz.open(str(pdf_path))
        total_pages = len(doc)
        paper_img_dir = settings.page_img_dir / f"paper_{paper_id}"
        paper_img_dir.mkdir(parents=True, exist_ok=True)

        zoom = settings.pdf_render_dpi / 72.0
        matrix = fitz.Matrix(zoom, zoom)
        running_matter = _detect_running_matter(doc)
        local_section = "正文"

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

            ordered_md_local, local_blocks, local_ft, local_formulas = _extract_ordered_blocks_pymupdf(
                page, initial_section=local_section, running_matter=running_matter,
            )
            local_pages_data.append({"blocks": local_blocks})
            for block in local_blocks:
                if block["block_type"] == "heading":
                    local_section = block["section"]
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

        # 纯扫描版 PDF 自动兜底 OCR（整篇抽出的纯文字少于 300 字时对前 5 页调 VLM）；原生 PDF 极速入库零 VLM
        total_raw_chars = sum(len((p.get("raw_pdf_text") or "").strip()) for p in pages_data)
        is_scanned_pdf = total_pages > 0 and total_raw_chars < 300
        auto_vlm_limit = (
            min(5, total_pages)
            if is_scanned_pdf
            else (settings.smart_vlm_key_pages if settings.max_vlm_pages_per_paper == 0 else 0)
        )
        if use_real_api and auto_vlm_limit > 0:
            key_vlm_pages = (
                list(range(1, auto_vlm_limit + 1))
                if is_scanned_pdf
                else _select_key_vlm_pages(pages_data, doc, limit=auto_vlm_limit)
            )
            pages_by_no = {int(p["page_num"]): p for p in pages_data}
            for k_idx, kpno in enumerate(key_vlm_pages, start=1):
                p_entry = pages_by_no.get(kpno)
                if not p_entry:
                    continue
                with db_session() as conn:
                    conn.execute(
                        "UPDATE papers SET parse_progress = ?, updated_at = ? WHERE id = ?",
                        (f"关键页视觉精读 ({k_idx}/{len(key_vlm_pages)} · 第 {kpno} 页)...", now_iso(), paper_id),
                    )
                try:
                    prompt = _INTERNAL_VLM_PAGE_OCR_INSTRUCTION.replace(
                        "[[RAW_TEXT_HINT]]", (p_entry["ordered_markdown"] or "")[:3500]
                    )
                    vlm_raw = ai_client.call_vlm_with_image(
                        prompt=prompt,
                        image_path_or_url=p_entry["image_path"],
                        system_prompt=build_system_prompt(),
                    )
                    parsed_vlm = parse_json_from_text(vlm_raw, default=None)
                    if isinstance(parsed_vlm, dict):
                        p_entry["ordered_markdown"] = parsed_vlm.get("ordered_markdown") or p_entry["ordered_markdown"]
                        if parsed_vlm.get("figures_tables"):
                            p_entry["figures_tables"] = parsed_vlm["figures_tables"]
                        if parsed_vlm.get("formulas"):
                            p_entry["formulas"] = parsed_vlm["formulas"]
                        p_entry["parse_source"] = f"vlm_key:{settings.get_effective_vlm_model()}"
                    elif vlm_raw:
                        p_entry["ordered_markdown"] = vlm_raw
                        p_entry["parse_source"] = f"vlm_key_text:{settings.get_effective_vlm_model()}"
                except Exception as exc:
                    vlm_errors.append(f"关键页第 {kpno} 页 VLM 精读降级: {exc}")

        _annotate_section_paths(local_pages_data)
        _annotate_section_paths(pages_data)
        _associate_local_figures_and_tables(pages_data)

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
                skip_sec_kw = (
                    "reference", "bibliography", "acknowledg", "ethics", "broader impact",
                    "appendix", "supplementary", "参考文献", "致谢", "附录",
                )
                secondary_sec_kw = ("related work", "background", "preliminar", "相关工作")

                core_entries: list[tuple[int, str]] = []
                secondary_entries: list[tuple[int, str]] = []
                reached_tail = False

                for p in pages_data:
                    pno = int(p["page_num"])
                    core_parts: list[str] = []
                    sec_parts: list[str] = []
                    for blk in p.get("blocks") or []:
                        btype = blk.get("block_type")
                        sec_raw = (blk.get("section") or "").strip()
                        sec_low = _section_name(sec_raw)
                        content = (blk.get("content") or "").strip()
                        if not content or btype in {"rotated_text", "figure_text", "footnote"}:
                            continue
                        if any(k in sec_low for k in skip_sec_kw):
                            if btype == "heading" and any(k in sec_low for k in ("reference", "bibliography", "appendix", "参考文献", "附录")):
                                reached_tail = True
                            continue
                        if reached_tail and btype != "heading":
                            continue
                        if reached_tail and btype == "heading":
                            if any(k in sec_low for k in ("limitation", "conclusion", "discussion", "局限", "结论")):
                                reached_tail = False
                            else:
                                continue

                        line = f"## {content}" if btype == "heading" else content
                        if any(k in sec_low for k in secondary_sec_kw):
                            sec_parts.append(line)
                        else:
                            core_parts.append(line)

                    ft_desc = ""
                    if p["figures_tables"] and core_parts:
                        ft_desc = "\n[本页图表信息]: " + json.dumps(p["figures_tables"], ensure_ascii=False)
                    if core_parts:
                        core_entries.append((pno, f"=== [Page {pno}] ===\n" + "\n".join(core_parts) + ft_desc))
                    if sec_parts:
                        secondary_entries.append((pno, f"=== [Page {pno} · Related/Background] ===\n" + "\n".join(sec_parts)))

                # 核心章节（摘要/引言/方法/实验/结论与局限性）全部保留原文，仅在剩余预算充裕时补充次要章节
                max_budget = 48000
                chosen: list[tuple[int, str]] = list(core_entries)
                used_chars = sum(len(txt) for _, txt in chosen)
                for pno, txt in secondary_entries:
                    if used_chars + len(txt) + 4 <= max_budget:
                        chosen.append((pno, txt))
                        used_chars += len(txt) + 2
                chosen.sort(key=lambda x: x[0])
                combined_content = "\n\n".join(txt for _, txt in chosen)
                if len(combined_content) > max_budget:
                    # 极端超长论文保头保尾（确保摘要/方法与文末 Limitations/Conclusion 均完整保留）
                    head_cut = int(max_budget * 0.72)
                    tail_cut = max_budget - head_cut - 40
                    combined_content = (
                        combined_content[:head_cut]
                        + "\n\n... [中间部分过长已省略] ...\n\n"
                        + combined_content[-tail_cut:]
                    )

                llm_raw = ai_client.call_llm_chat(
                    user_prompt=load_prompt_md(
                        "paper_summary.md",
                        {
                            "PAPER_ID": str(paper_id),
                            "PAPER_PAGES_CONTENT": combined_content,
                        },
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
        metadata = structured_result.setdefault("metadata", {})
        if not isinstance(metadata, dict):
            raise ValueError("论文结构化 metadata 必须为对象")
        # 摘要是有明确版面边界的原文，不让语义模型概述或关键词命中覆盖它；年份与会议名若模型未返回则用本地页眉提取补齐。
        metadata["abstract"] = _extract_abstract(local_pages_data) or _extract_abstract(pages_data)
        if not (metadata.get("year") or "").strip():
            metadata["year"] = _publication_year(local_pages_data) or _publication_year(pages_data)
        if not (metadata.get("venue") or "").strip():
            metadata["venue"] = _publication_venue(local_pages_data) or _publication_venue(pages_data)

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
            (
                "解析完成（真实 VLM + LLM + Embedding API）"
                if settings.max_vlm_pages_per_paper > 0
                else "解析完成（本地版面解析 + LLM + Embedding API）"
            )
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
            is_local_mode = extraction_mode == "local_heuristic_no_api_key"
            meta_authors = (meta.get("authors") or "").strip()
            conn.execute(
                """
                UPDATE papers
                SET title = ?,
                    authors = CASE WHEN ? THEN COALESCE(NULLIF(authors, ''), ?) ELSE COALESCE(NULLIF(?, ''), authors) END,
                    year = CASE WHEN ? THEN ? ELSE COALESCE(NULLIF(?, ''), year) END,
                    venue = COALESCE(NULLIF(?, ''), venue),
                    abstract = ?,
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
                    is_local_mode,
                    meta_authors,
                    meta_authors,
                    is_local_mode,
                    str(meta.get("year") or "").strip(),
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

        # Step 5: 自动同步更新该论文所属专题的三张科研关系图（UC03/UC04/UC05）
        try:
            from app.services.graph_service import rebuild_topic_graphs

            with db_session() as conn:
                tids = {
                    int(r["tid"])
                    for r in conn.execute(
                        """
                        SELECT folder_id AS tid FROM papers WHERE id = ? AND folder_id IS NOT NULL
                        UNION
                        SELECT topic_id AS tid FROM topic_papers WHERE paper_id = ?
                        """,
                        (paper_id, paper_id),
                    ).fetchall()
                }
            for tid in tids:
                rebuild_topic_graphs(tid)
        except Exception:
            pass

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

        highlights = conn.execute(
            """
            SELECT id, paper_id, page_num, selection_mode, selected_text, rects_json, color, note_id, created_at
            FROM paper_highlights
            WHERE paper_id = ?
            ORDER BY page_num ASC, id ASC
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
            "highlights": [
                {
                    "id": int(h["id"]),
                    "paper_id": int(h["paper_id"]),
                    "page_num": int(h["page_num"]),
                    "selection_mode": h["selection_mode"],
                    "selected_text": h["selected_text"],
                    "rects": json_loads_safe(h["rects_json"], []),
                    "color": h["color"],
                    "note_id": h["note_id"],
                    "created_at": h["created_at"],
                }
                for h in highlights
            ],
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
        conn.execute(
            "UPDATE notes SET topic_id = ?, updated_at = ? WHERE paper_id = ? AND source_type != 'comparison'",
            (target_folder_id, now_iso(), paper_id),
        )
        conn.execute("DELETE FROM topic_papers WHERE paper_id = ?", (paper_id,))
        conn.execute(
            "DELETE FROM paper_relations WHERE source_paper_id = ? OR target_paper_id = ?",
            (paper_id, paper_id),
        )
        conn.execute(
            "INSERT INTO topic_papers (topic_id, paper_id, added_at) VALUES (?, ?, ?)",
            (target_folder_id, paper_id, now_iso()),
        )
    try:
        from app.services.graph_service import rebuild_topic_graph

        rebuild_topic_graph(target_folder_id, use_llm=False)
    except Exception:
        pass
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
