"""
跨论文亲疏关系图谱核心服务（单底图 · 四视角 · 两段式构图 · 人工锁保护）。
"""

import json
import math
import re
from pathlib import Path
from typing import Any

from app.database import db_session, json_loads_safe, now_iso
from app.prompts import build_system_prompt, load_prompt_md
from app.services.ai_client import ai_client, local_fallback_embedding, parse_json_from_text
from app.services.retriever import cosine_similarity, lexical_overlap_score

# V1 默认经验权重（集中可配置，便于后续基于真实论文库微调）
DEFAULT_WEIGHTS: dict[str, float] = {
    "method": 0.35,
    "problem": 0.25,
    "dataset": 0.20,
    "citation": 0.20,
}

DEFAULT_MIN_STRENGTH = 0.35
CITATION_STRENGTH_FLOOR = 0.50
MAX_EDGES_PER_NODE = 4
MAX_TOTAL_EDGES = 25

RELATION_CATEGORIES: dict[str, dict[str, str]] = {
    "evolution": {"label": "演进与继承", "color": "#2563eb"},
    "comparison": {"label": "平行与对比", "color": "#16a34a"},
    "complement": {"label": "互补与融合", "color": "#9333ea"},
    "association": {"label": "关联与背景", "color": "#ea580c"},
}

STANDARD_RELATION_LABELS: list[dict[str, Any]] = [
    {"category": "evolution", "label": "继承拓展", "is_directed": True, "verb": "继承拓展了"},
    {"category": "evolution", "label": "痛点改进", "is_directed": True, "verb": "痛点改进了"},
    {"category": "evolution", "label": "基础依赖", "is_directed": True, "verb": "基础依赖于"},
    {"category": "comparison", "label": "同题竞争", "is_directed": False, "verb": "同题竞争"},
    {"category": "comparison", "label": "质疑/反驳", "is_directed": True, "verb": "质疑/反驳了"},
    {"category": "complement", "label": "方法互补", "is_directed": False, "verb": "方法互补"},
    {"category": "association", "label": "背景引用", "is_directed": True, "verb": "背景引用了"},
    {"category": "association", "label": "共用基准", "is_directed": False, "verb": "共用基准"},
    {"category": "association", "label": "综述涵盖", "is_directed": True, "verb": "综述涵盖了"},
]

_KNOWN_DATASETS: list[tuple[str, str]] = [
    ("ShareGPT", r"\bShareGPT(?:\-\d{4})?\b"),
    ("WMT 2014 English-German", r"\bWMT\s*2014\s+English[\-\s](?:to[\-\s])?German\b"),
    ("WMT 2014 English-French", r"\bWMT\s*2014\s+English[\-\s](?:to[\-\s])?French\b"),
    ("WMT 2014", r"\bWMT\s*2014\b"),
    ("WSJ", r"\b(?:WSJ|Wall Street Journal)\b"),
    ("HotpotQA", r"\bHotpotQA\b"),
    ("2WikiMultiHopQA", r"\b2WikiMultiHopQA\b"),
    ("MuSiQue", r"\bMuSiQue\b"),
    ("LoCoMo", r"\bLoCoMo\b"),
    ("LongMemEval", r"\bLongMemEval(?:\-S)?\b"),
    ("MultiAgentBench", r"\bMultiAgentBench\b"),
    ("ALFWorld", r"\bALFWorld\b"),
    ("SciWorld", r"\bSciWorld\b"),
    ("BabyAI", r"\bBabyAI\b"),
    ("WebArena", r"\bWebArena\b"),
    ("BrowseComp", r"\bBrowseComp\b"),
    ("GAIA", r"\bGAIA\b"),
    ("MMLU", r"\bMMLU(?:\-Pro)?\b"),
    ("GSM8K", r"\bGSM8K\b"),
    ("HumanEval", r"\bHumanEval\b"),
    ("MBPP", r"\bMBPP\b"),
    ("SWE-bench", r"\bSWE\-bench\b"),
    ("SQuAD", r"\bSQuAD(?:\s*2\.0)?\b"),
    ("NarrativeQA", r"\bNarrativeQA\b"),
    ("Qasper", r"\bQasper\b"),
    ("ImageNet", r"\bImageNet\b"),
    ("COCO", r"\b(?:MS\-?)?COCO\b"),
    ("GLUE", r"\bGLUE\b"),
    ("SuperGLUE", r"\bSuperGLUE\b"),
    ("arXiv", r"\barXiv(?:\s+long[\-\s]?context)?\b"),
]

_GENERIC_DATASET_SKIP = {
    "the", "this", "that", "our", "each", "all", "five", "two", "three", "multiple",
    "standard", "existing", "main", "other", "different", "various", "following",
    "long-horizon", "multi-turn", "web-navigation", "representative", "evaluation",
    "benchmark", "dataset", "corpus", "training", "testing", "validation", "real-world",
}

_TITLE_STOPWORDS = {
    "the", "and", "for", "with", "from", "that", "this", "via", "using", "towards",
    "toward", "into", "over", "under", "based", "large", "language", "model", "models",
    "llm", "llms", "learning", "neural", "networks", "network", "system", "systems",
    "paper", "study", "analysis", "approach", "method", "framework", "are", "all", "you", "need",
}


def _clean_field(text: str | None) -> str:
    val = (text or "").strip()
    if val in {"", "未提取", "未报告", "无"}:
        return ""
    return val


def _norm_ref_text(text: str) -> str:
    """去除 PDF 双栏换行连字符与标点差异，便于 References 稳健匹配。"""
    if not text:
        return ""
    dehyphen = re.sub(r"-\s*[\r\n]+\s*", "", text)
    dehyphen = re.sub(r"[\r\n]+", " ", dehyphen)
    return re.sub(r"[^a-z0-9\u4e00-\u9fff]+", " ", dehyphen.lower()).strip()


def _build_short_label(paper: dict[str, Any]) -> str:
    title = (paper.get("title") or "").strip()
    if not title:
        return f"P{paper['id']}"
    # 1. 标题冒号前如果是紧凑缩写/单词（如 AtomMem: / MemTree: / TRUCE:）直接采用
    colon = re.match(r"^([A-Za-z][A-Za-z0-9\-+]{2,18})\s*[:：\-—]", title)
    if colon:
        return colon.group(1)
    # 2. 从核心方法或摘要中识别明确的方法缩写（如 propose AgeMem / (AgeMem) / 提出 AgeMem）
    for src in (paper.get("core_method") or "", paper.get("abstract") or ""):
        m_abbr = re.search(
            r"(?:propose|introduce|present|develop|call(?:ed)?|提出|构建)\s+(?:an?\s+|the\s+)?([A-Z][A-Za-z0-9\-]{2,16})(?:\b|[（(])|"
            r"\(([A-Z][A-Za-z0-9\-]{2,14})\)",
            src,
        )
        if m_abbr:
            cand = m_abbr.group(1) or m_abbr.group(2)
            if cand and cand.lower() not in {
                "llm", "llms", "ltm", "stm", "rag", "pomdp", "grpo", "crud", "rl", "nlp", "ml",
                "our", "this", "novel", "new", "unified", "agentic", "memory", "framework", "method", "model",
            } and (any(c.isupper() for c in cand[1:]) or cand.isupper()):
                return cand
    # 3. 若上传文件名本身是干净的短英文缩写（如 AgeMem.pdf -> AgeMem）
    fname = Path(paper.get("file_name") or "").stem
    fname = re.sub(r"^folder\d+_[0-9a-f]{8,}_", "", fname, flags=re.IGNORECASE).strip()
    if re.fullmatch(r"[A-Za-z][A-Za-z0-9\-]{2,18}", fname) and fname.lower() not in {"paper", "simple", "test", "document"}:
        return fname
    if len(title) <= 22:
        return title
    words = title.split()
    if len(words) >= 3:
        short = " ".join(words[:3])
        return short if len(short) <= 24 else short[:22] + "…"
    return title[:20] + "…"


def _extract_datasets_for_paper(paper: dict[str, Any], pages: list[dict[str, Any]]) -> list[str]:
    found: set[str] = set()

    def scan(text: str) -> None:
        if not text:
            return
        for canonical, pattern in _KNOWN_DATASETS:
            if re.search(pattern, text, re.IGNORECASE):
                found.add(canonical)
        for m in re.finditer(r"\b([A-Z][A-Za-z0-9\-]{2,22})\s+(?:dataset|benchmark|corpus)\b", text):
            cand = m.group(1)
            if cand.lower() in _GENERIC_DATASET_SKIP:
                continue
            if any(cand.lower() == k.lower() for k in found):
                continue
            found.add(cand)

    # 优先仅从已提炼干净的 dataset 字段提取，避免正文/相关工作提及的其他数据集稀释重合度
    ds_field = _clean_field(paper.get("dataset"))
    if ds_field:
        scan(ds_field)

    # 仅当 dataset 字段为空或未能识别出具体基准名时，才回退扫描摘要与实验页
    if not found:
        scan(_clean_field(paper.get("evaluation")))
        scan(_clean_field(paper.get("abstract")))
        for pg in pages:
            raw = pg.get("raw_pdf_text") or ""
            if re.search(r"\b(experiment|evaluation|dataset|benchmark|setup|result)\b|实验|评测|数据集", raw, re.IGNORECASE):
                scan(raw)

    if "WMT 2014" in found and ("WMT 2014 English-German" in found or "WMT 2014 English-French" in found):
        found.discard("WMT 2014")
    # 避免纯 arXiv 预印本页眉误判为共用数据集
    if "arXiv" in found and not re.search(r"\barXiv\b", ds_field, re.IGNORECASE):
        found.discard("arXiv")

    return sorted(found)


def _dataset_jaccard(ds_a: list[str], ds_b: list[str]) -> tuple[list[str], float]:
    set_a = {d.lower(): d for d in ds_a}
    set_b = {d.lower(): d for d in ds_b}
    if not set_a or not set_b:
        return [], 0.0
    shared_keys = sorted(set(set_a.keys()) & set(set_b.keys()))
    union_keys = set(set_a.keys()) | set(set_b.keys())
    shared = [set_a[k] for k in shared_keys]
    score = len(shared_keys) / len(union_keys) if union_keys else 0.0
    return shared, score


def _first_author_surname(authors: str) -> str:
    if not authors:
        return ""
    first = re.split(r"[,;]| and ", authors)[0].strip()
    parts = [p for p in re.split(r"\s+", first) if p and not p.endswith(".")]
    return parts[-1] if parts else ""


_REF_HEADING_RE = re.compile(r"(?:^|\n)\s*(?:\d+\.?\s*)?(?:references|bibliography|参考文献)\s*(?:\n|$)", re.IGNORECASE)
_APPENDIX_HEADING_RE = re.compile(
    r"(?:^|\n)\s*(?:appendix(?:\s+[a-z0-9])?|supplementary\s+material|附录|A\.\s+[A-Z]|A\s+[A-Z][a-z]+)\b",
    re.IGNORECASE,
)


def _extract_reference_pages(pages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """
    严格定位论文的 References 区域，并在遇到 Appendix / 附录标题时立即截断停止，
    防止把附录里的 Prompt 模板或补充说明误扫成参考文献。
    """
    if not pages:
        return []
    ref_start_idx: int | None = None
    for idx, pg in enumerate(pages):
        raw = pg.get("raw_pdf_text") or ""
        if _REF_HEADING_RE.search(raw):
            ref_start_idx = idx
            break

    if ref_start_idx is None:
        return []

    ref_slices: list[dict[str, Any]] = []
    for offset, pg in enumerate(pages[ref_start_idx:]):
        raw = pg.get("raw_pdf_text") or ""
        segment = raw
        if offset == 0:
            m_ref = _REF_HEADING_RE.search(raw)
            if m_ref:
                segment = raw[m_ref.start() :]
        # 若本页出现 Appendix / 附录标题，则仅保留其之前的部分并立即结束扫描
        m_app = _APPENDIX_HEADING_RE.search(segment)
        if m_app:
            before = segment[: m_app.start()].strip()
            if before:
                ref_slices.append({"page_num": pg["page_num"], "raw_pdf_text": before})
            break
        if segment.strip():
            ref_slices.append({"page_num": pg["page_num"], "raw_pdf_text": segment})
    return ref_slices


def _check_one_way_citation(
    citing_pages: list[dict[str, Any]],
    cited_paper: dict[str, Any],
) -> tuple[bool, int | None, str]:
    """检测 citing_pages 是否引用了 cited_paper，返回 (是否命中, 页码, 原文摘录)。"""
    title_norm = _norm_ref_text(cited_paper.get("title") or "")
    all_title_words = [w for w in title_norm.split() if len(w) >= 3]
    key_words = [w for w in all_title_words if w not in _TITLE_STOPWORDS]
    target_words = (key_words if len(key_words) >= 3 else all_title_words)[:8]

    surname = _first_author_surname(cited_paper.get("authors") or "").lower()
    year = (cited_paper.get("year") or "").strip()

    ref_pages = _extract_reference_pages(citing_pages)
    # 1. 严格在 References 区域内匹配（保留原始词序含 of/in 等介词做连续标题短语命中，或同一条目内高词覆盖）
    raw_title_words = title_norm.split()
    if len(target_words) >= 2 and ref_pages:
        phrase_key = " ".join(raw_title_words[:6]) if len(raw_title_words) >= 6 else title_norm
        for pg in ref_pages:
            raw = pg.get("raw_pdf_text") or ""
            cleaned_raw = re.sub(r"-\s*[\r\n]+\s*", "", raw)
            norm_pg = _norm_ref_text(cleaned_raw)
            if not norm_pg:
                continue

            hit = False
            anchor_word = target_words[0]
            if len(phrase_key) >= 20 and phrase_key in norm_pg:
                hit = True
            else:
                pg_tokens = set(norm_pg.split())
                matched_words = [w for w in target_words if w in pg_tokens]
                coverage = len(matched_words) / len(target_words)
                if coverage >= 0.75:
                    low_raw = cleaned_raw.lower()
                    for m in re.finditer(re.escape(matched_words[0]), low_raw):
                        win_raw = cleaned_raw[max(0, m.start() - 140) : m.end() + 240]
                        win = _norm_ref_text(win_raw)
                        win_tokens = set(win.split())
                        win_cov = sum(1 for w in target_words if w in win_tokens) / len(target_words)
                        has_author = bool(surname and len(surname) >= 3 and surname in win_tokens)
                        has_year = bool(year and year in win_tokens)
                        # 局部条目内必须同时具备高标题覆盖 + (作者姓氏或明确年份)，避免通用词误判
                        if win_cov >= 0.80 and (has_author or has_year):
                            hit = True
                            anchor_word = matched_words[0]
                            break

            if hit:
                snippet = _extract_snippet(cleaned_raw, anchor_word, year=year)
                return True, int(pg["page_num"]), snippet

    # 2. 兜底扫描正文中的明确 (Author, Year) 引用（仅在非附录、且作者姓氏+年份紧邻出现时触发）
    if surname and len(surname) >= 3 and year:
        pat = re.compile(rf"\b{re.escape(surname)}\b(?:\s+et\s+al\.?)?,?\s*\(?\s*{re.escape(year)}\b", re.IGNORECASE)
        for pg in citing_pages:
            raw = re.sub(r"-\s*[\r\n]+\s*", "", pg.get("raw_pdf_text") or "")
            if _APPENDIX_HEADING_RE.search(raw[:220]):
                break
            m = pat.search(raw)
            if m:
                start = max(0, m.start() - 60)
                end = min(len(raw), m.end() + 100)
                snippet = re.sub(r"\s+", " ", raw[start:end]).strip()[:180]
                return True, int(pg["page_num"]), snippet

    return False, None, ""


def _extract_snippet(raw_text: str, anchor: str, year: str = "") -> str:
    low = raw_text.lower()
    idx = low.find(anchor.lower())
    if idx == -1 and year:
        idx = low.find(year)
    if idx == -1:
        return re.sub(r"\s+", " ", raw_text).strip()[:160]
    start = max(0, idx - 60)
    end = min(len(raw_text), idx + 120)
    return re.sub(r"\s+", " ", raw_text[start:end]).strip()[:180]


def _scan_bidirectional_citation(
    pa: dict[str, Any],
    pb: dict[str, Any],
    pages_by_pid: dict[int, list[dict[str, Any]]],
) -> tuple[bool, str, int | None, str]:
    """
    双向扫描引用关系。
    返回 (citation_hit, citation_dir, evidence_page, evidence_snippet)
    citation_dir: 'a_cites_b' | 'b_cites_a' | 'mutual' | 'none'
    """
    a_cites_b, page_a, snip_a = _check_one_way_citation(pages_by_pid.get(pa["id"], []), pb)
    b_cites_a, page_b, snip_b = _check_one_way_citation(pages_by_pid.get(pb["id"], []), pa)

    if a_cites_b and b_cites_a:
        return True, "mutual", page_a or page_b, snip_a or snip_b
    if a_cites_b:
        return True, "a_cites_b", page_a, snip_a
    if b_cites_a:
        return True, "b_cites_a", page_b, snip_b
    return False, "none", None, ""


def _load_topic_papers(conn, topic_id: int) -> tuple[list[dict[str, Any]], int]:
    rows = conn.execute(
        """
        SELECT p.id, p.folder_id, p.file_name, p.title, p.authors, p.year, p.venue, p.abstract,
               p.page_count, p.main_figure_path, p.main_figure_page, p.main_figure_label,
               p.parse_status,
               sf.research_problem, sf.motivation, sf.core_method, sf.innovation,
               sf.architecture, sf.dataset, sf.evaluation, sf.advantages, sf.limitations,
               sf.field_evidences_json
        FROM papers p
        LEFT JOIN paper_structured_fields sf ON sf.paper_id = p.id
        WHERE p.folder_id = ?
           OR p.id IN (SELECT paper_id FROM topic_papers WHERE topic_id = ?)
        ORDER BY p.id ASC
        """,
        (topic_id, topic_id),
    ).fetchall()

    ready_papers: list[dict[str, Any]] = []
    skipped_count = 0
    for r in rows:
        status = r["parse_status"] or "pending"
        if status not in {"completed", "partial"}:
            skipped_count += 1
            continue
        has_fig = bool(r["main_figure_path"] and Path(r["main_figure_path"]).exists())
        paper = {
            "id": int(r["id"]),
            "file_name": r["file_name"] or "",
            "title": r["title"] or f"Paper {r['id']}",
            "authors": r["authors"] or "",
            "year": r["year"] or "",
            "venue": r["venue"] or "",
            "abstract": r["abstract"] or "",
            "page_count": int(r["page_count"] or 0),
            "parse_status": status,
            "has_main_figure": has_fig,
            "main_figure_url": f"/api/papers/{int(r['id'])}/main-figure" if has_fig else "",
            "main_figure_page": r["main_figure_page"],
            "main_figure_label": r["main_figure_label"] or "",
            "research_problem": _clean_field(r["research_problem"]),
            "motivation": _clean_field(r["motivation"]),
            "core_method": _clean_field(r["core_method"]),
            "innovation": _clean_field(r["innovation"]),
            "architecture": _clean_field(r["architecture"]),
            "dataset": _clean_field(r["dataset"]),
            "evaluation": _clean_field(r["evaluation"]),
            "advantages": _clean_field(r["advantages"]),
            "limitations": _clean_field(r["limitations"]),
            "evidences": json_loads_safe(r["field_evidences_json"], {}),
        }
        paper["short_label"] = _build_short_label(paper)
        ready_papers.append(paper)
    return ready_papers, skipped_count


def _load_pages_for_papers(conn, paper_ids: list[int]) -> dict[int, list[dict[str, Any]]]:
    if not paper_ids:
        return {}
    placeholders = ",".join("?" for _ in paper_ids)
    rows = conn.execute(
        f"SELECT paper_id, page_num, raw_pdf_text FROM paper_pages WHERE paper_id IN ({placeholders}) ORDER BY paper_id ASC, page_num ASC",
        paper_ids,
    ).fetchall()
    result: dict[int, list[dict[str, Any]]] = {pid: [] for pid in paper_ids}
    for r in rows:
        result[int(r["paper_id"])].append(
            {
                "page_num": int(r["page_num"]),
                "raw_pdf_text": r["raw_pdf_text"] or "",
            }
        )
    return result


def _compute_pairwise_similarities(
    texts_by_pid: dict[int, str],
    pids: list[int],
) -> dict[tuple[int, int], float]:
    """
    批量计算两两文本语义相似度：
    - 配置在线 Key 时优先走在线 Embedding 余弦相似度；
    - 离线或降级时走 local_fallback_embedding 余弦 + lexical_overlap_score 混合分；
    - 当论文数 >= 4 且分布过窄时，执行温和区间拉伸，避免节点扎堆。
    """
    if len(pids) < 2:
        return {}

    ordered_texts = [texts_by_pid.get(pid, "") for pid in pids]
    vecs: list[list[float]] | None = None
    used_online = False

    if ai_client.is_configured:
        try:
            vecs, mode = ai_client.embed_texts([t or "empty" for t in ordered_texts])
            used_online = mode != "local_fallback_hash"
        except Exception:
            vecs = None

    if vecs is None:
        vecs = [local_fallback_embedding(t) for t in ordered_texts]

    vec_by_pid = {pid: vecs[idx] for idx, pid in enumerate(pids)}
    raw_scores: dict[tuple[int, int], float] = {}

    for i in range(len(pids)):
        for j in range(i + 1, len(pids)):
            pa, pb = pids[i], pids[j]
            ta, tb = texts_by_pid.get(pa, ""), texts_by_pid.get(pb, "")
            if not ta or not tb:
                raw_scores[(pa, pb)] = 0.0
                continue
            cos = max(0.0, cosine_similarity(vec_by_pid[pa], vec_by_pid[pb]))
            if used_online:
                score = cos
            else:
                lex = max(lexical_overlap_score(ta, tb), lexical_overlap_score(tb, ta))
                score = 0.58 * cos + 0.42 * lex
            raw_scores[(pa, pb)] = max(0.0, min(1.0, score))

    # 论文数 >= 4 且相似度分布偏窄时做温和拉伸，保留零值不变
    non_zero = [v for v in raw_scores.values() if v > 0.01]
    if len(pids) >= 4 and len(non_zero) >= 3:
        lo, hi = min(non_zero), max(non_zero)
        span = hi - lo
        if 0.02 < span < 0.38:
            target_lo = max(0.16, lo * 0.85)
            target_hi = min(0.90, max(hi, 0.78))
            for pair, val in list(raw_scores.items()):
                if val > 0.01:
                    normed = (val - lo) / span
                    raw_scores[pair] = round(target_lo + normed * (target_hi - target_lo), 4)

    return raw_scores


def _fallback_classify_pair(
    pa: dict[str, Any],
    pb: dict[str, Any],
    method_sim: float,
    problem_sim: float,
    shared_datasets: list[str],
    citation_hit: bool,
    citation_dir: str,
) -> dict[str, Any]:
    """无 LLM API Key 或单批 LLM 调用失败时的确定性规则定性兜底。"""
    src_id, tgt_id = min(pa["id"], pb["id"]), max(pa["id"], pb["id"])

    if citation_hit:
        if citation_dir == "a_cites_b":
            src_id, tgt_id = pa["id"], pb["id"]
        elif citation_dir == "b_cites_a":
            src_id, tgt_id = pb["id"], pa["id"]
        else:
            # mutual 时按年份较新者为施动方
            ya, yb = _parse_year(pa.get("year")), _parse_year(pb.get("year"))
            src_id, tgt_id = (pa["id"], pb["id"]) if ya >= yb else (pb["id"], pa["id"])

        src_paper = pa if src_id == pa["id"] else pb
        tgt_paper = pb if tgt_id == pb["id"] else pa
        if method_sim >= 0.58 and problem_sim >= 0.52:
            return {
                "source_paper_id": src_id,
                "target_paper_id": tgt_id,
                "relation_category": "evolution",
                "relation_label": "继承拓展",
                "is_directed": True,
                "rationale": f"{src_paper['short_label']} 引用了 {tgt_paper['short_label']}，且两者在研究问题与核心方法上高度承接。",
            }
        return {
            "source_paper_id": src_id,
            "target_paper_id": tgt_id,
            "relation_category": "association",
            "relation_label": "背景引用",
            "is_directed": True,
            "rationale": f"{src_paper['short_label']} 在文献中引用了 {tgt_paper['short_label']} 作为相关工作或研究背景。",
        }

    if shared_datasets and method_sim < 0.55:
        ds_text = "、".join(shared_datasets[:3])
        return {
            "source_paper_id": src_id,
            "target_paper_id": tgt_id,
            "relation_category": "association",
            "relation_label": "共用基准",
            "is_directed": False,
            "rationale": f"两篇论文均在 {ds_text} 上开展实验评测，技术路线各有侧重，适合横向对比。",
        }

    if problem_sim >= 0.55 and method_sim >= 0.55:
        return {
            "source_paper_id": src_id,
            "target_paper_id": tgt_id,
            "relation_category": "comparison",
            "relation_label": "同题竞争",
            "is_directed": False,
            "rationale": f"两篇论文聚焦相近研究问题且核心方法高度接近，属于同一任务方向下的并行竞争方案。",
        }

    if problem_sim >= 0.52 and method_sim < 0.55:
        return {
            "source_paper_id": src_id,
            "target_paper_id": tgt_id,
            "relation_category": "complement",
            "relation_label": "方法互补",
            "is_directed": False,
            "rationale": f"两篇论文面向相近研究目标但采用差异化技术切入点，具有组合或互补潜力。",
        }

    return {
        "source_paper_id": src_id,
        "target_paper_id": tgt_id,
        "relation_category": "association",
        "relation_label": "语义相关",
        "is_directed": False,
        "rationale": "两篇论文在主题表述与研究背景上存在一定语义关联。",
    }


def _parse_year(year_str: str | None) -> int:
    m = re.search(r"(19|20)\d{2}", year_str or "")
    return int(m.group(0)) if m else 0


def _sparsify_candidates(
    all_pairs: list[dict[str, Any]],
    pids: list[int],
    min_strength: float,
) -> list[dict[str, Any]]:
    """
    候选边稀疏化裁剪：
    1. 先保留 strength >= min_strength 或 citation_hit == True 的边；
    2. 按 strength 降序限制单节点最多 MAX_EDGES_PER_NODE 条边、全图最多 MAX_TOTAL_EDGES 条边；
    3. 若某论文无边过线且存在其他论文，为其保底保留 1 条最亲近弱边（避免完全脱节）。
    """
    if len(pids) < 2 or not all_pairs:
        return []

    sorted_all = sorted(all_pairs, key=lambda x: x["strength"], reverse=True)
    above = [
        item
        for item in sorted_all
        if item["strength"] >= min_strength or item["breakdown"].get("citation_hit")
    ]

    selected: list[dict[str, Any]] = []
    selected_keys: set[tuple[int, int]] = set()
    degree: dict[int, int] = {pid: 0 for pid in pids}

    for item in above:
        if len(selected) >= MAX_TOTAL_EDGES:
            break
        a, b = item["pair_key"]
        if degree[a] >= MAX_EDGES_PER_NODE or degree[b] >= MAX_EDGES_PER_NODE:
            continue
        selected.append(item)
        selected_keys.add((a, b))
        degree[a] += 1
        degree[b] += 1

    # 为无边过线的孤立论文保底保留 1 条最亲近弱边
    for pid in pids:
        if degree[pid] > 0:
            continue
        best = next(
            (
                item
                for item in sorted_all
                if pid in item["pair_key"] and item["pair_key"] not in selected_keys
            ),
            None,
        )
        if best and len(selected) < MAX_TOTAL_EDGES + len(pids):
            a, b = best["pair_key"]
            selected.append(best)
            selected_keys.add((a, b))
            degree[a] += 1
            degree[b] += 1

    return selected


def _enrich_candidates_with_llm(
    candidates: list[dict[str, Any]],
    papers_by_pid: dict[int, dict[str, Any]],
) -> dict[tuple[int, int], dict[str, Any]]:
    """单批调用 LLM 对裁剪后的候选边进行 4 大类 + 9 细标签定性与一句话理由生成。"""
    if not candidates or not ai_client.is_configured:
        return {}

    involved_pids = sorted({pid for c in candidates for pid in c["pair_key"]})
    papers_summary = [
        {
            "paper_id": pid,
            "title": papers_by_pid[pid]["title"],
            "short_label": papers_by_pid[pid]["short_label"],
            "year": papers_by_pid[pid]["year"],
            "research_problem": papers_by_pid[pid]["research_problem"][:240],
            "core_method": papers_by_pid[pid]["core_method"][:280],
            "limitations": papers_by_pid[pid]["limitations"][:200],
        }
        for pid in involved_pids
    ]
    pair_payload = [
        {
            "paper_a_id": c["pair_key"][0],
            "paper_b_id": c["pair_key"][1],
            "strength": c["strength"],
            "method_sim": c["breakdown"]["method_sim"],
            "problem_sim": c["breakdown"]["problem_sim"],
            "shared_datasets": c["breakdown"]["shared_datasets"],
            "citation_hit": c["breakdown"]["citation_hit"],
            "citation_dir": c["breakdown"]["citation_dir"],
            "evidence_snippet": c["evidence_snippet"][:140],
        }
        for c in candidates
    ]

    try:
        prompt = load_prompt_md(
            "paper_relation_typing.md",
            {
                "PAPERS_SUMMARY": json.dumps(papers_summary, ensure_ascii=False, indent=2),
                "CANDIDATE_PAIRS": json.dumps(pair_payload, ensure_ascii=False, indent=2),
            },
        )
        raw = ai_client.call_llm_chat(
            user_prompt=prompt,
            system_prompt=build_system_prompt("你是学术文献关系图谱构建专家，只输出严格 JSON 数组。"),
            temperature=0.1,
        )
        parsed = parse_json_from_text(raw, default=None)
        if not isinstance(parsed, list):
            return {}
    except Exception:
        return {}

    valid_pairs = {c["pair_key"] for c in candidates}
    typed: dict[tuple[int, int], dict[str, Any]] = {}
    for item in parsed:
        if not isinstance(item, dict):
            continue
        try:
            src = int(item.get("source_paper_id"))
            tgt = int(item.get("target_paper_id"))
        except (TypeError, ValueError):
            continue
        if src == tgt:
            continue
        pair_key = (min(src, tgt), max(src, tgt))
        if pair_key not in valid_pairs:
            continue
        cat = str(item.get("relation_category") or "association").strip()
        if cat not in RELATION_CATEGORIES:
            cat = "association"
        label = str(item.get("relation_label") or "语义相关").strip()[:40] or "语义相关"
        is_directed = bool(item.get("is_directed", False))
        rationale = str(item.get("rationale") or "").strip()[:260]
        if not is_directed:
            src, tgt = pair_key
        sec_labels = [
            str(x).strip()[:20]
            for x in (item.get("secondary_labels") or [])
            if str(x).strip()
        ][:3]
        typed[pair_key] = {
            "source_paper_id": src,
            "target_paper_id": tgt,
            "relation_category": cat,
            "relation_label": label,
            "is_directed": is_directed,
            "rationale": rationale,
            "perspective": {
                "secondary_labels": sec_labels,
                "common_ground": str(item.get("common_ground") or "").strip()[:180],
                "key_difference": str(item.get("key_difference") or "").strip()[:200],
                "evolution_note": str(item.get("evolution_note") or "").strip()[:180],
            },
        }
    return typed


def _build_fallback_perspective(
    pa: dict[str, Any],
    pb: dict[str, Any],
    bd: dict[str, Any],
    typed: dict[str, Any],
) -> dict[str, Any]:
    """当未调用 LLM 或部分透视字段缺失时，基于两篇真实字段和四维证据生成准确的立体双篇透视。"""
    existing = typed.get("perspective") if isinstance(typed.get("perspective"), dict) else {}
    sec_labels: list[str] = list(existing.get("secondary_labels") or [])
    if not sec_labels:
        for ds in (bd.get("shared_datasets") or [])[:2]:
            sec_labels.append(f"共用 {ds}")
        if bd.get("citation_hit"):
            sec_labels.append("存在直接引用")
        if float(bd.get("method_sim") or 0) >= 0.65 and len(sec_labels) < 3:
            sec_labels.append("方法高度相似")
        elif float(bd.get("problem_sim") or 0) >= 0.65 and len(sec_labels) < 3:
            sec_labels.append("同域研究问题")

    common_ground = str(existing.get("common_ground") or "").strip()
    if not common_ground:
        ds_list = bd.get("shared_datasets") or []
        if ds_list:
            common_ground = f"两篇均围绕相近研究问题展开，且都在 {'、'.join(ds_list[:2])} 基准上进行了评测。"
        elif float(bd.get("problem_sim") or 0) >= 0.55:
            common_ground = f"{pa['short_label']} 与 {pb['short_label']} 聚焦相近的核心研究瓶颈与任务目标。"
        else:
            common_ground = f"{pa['short_label']} 与 {pb['short_label']} 属于同一研究专题下的相关探索。"

    key_difference = str(existing.get("key_difference") or "").strip()
    if not key_difference:
        ma = (pa.get("core_method") or pa.get("title") or "")[:55]
        mb = (pb.get("core_method") or pb.get("title") or "")[:55]
        key_difference = f"{pa['short_label']} 侧重「{ma}…」；{pb['short_label']} 侧重「{mb}…」。"

    evolution_note = str(existing.get("evolution_note") or "").strip()
    if not evolution_note:
        if typed.get("is_directed"):
            src_p = pa if int(typed["source_paper_id"]) == pa["id"] else pb
            tgt_p = pb if src_p["id"] == pa["id"] else pa
            evolution_note = f"{src_p['short_label']} 对 {tgt_p['short_label']} 存在「{typed.get('relation_label', '关联')}」方向性承接。"
        else:
            evolution_note = "两者属于并行独立技术路线，暂未检测到直接前后继承证据。"

    return {
        "secondary_labels": sec_labels[:3],
        "common_ground": common_ground,
        "key_difference": key_difference,
        "evolution_note": evolution_note,
    }


_CLUSTER_PALETTES: list[dict[str, str]] = [
    {"fill": "rgba(37, 99, 235, 0.06)", "stroke": "#93c5fd", "node_bg": "#eff6ff", "node_border": "#2563eb", "text": "#1d4ed8"},
    {"fill": "rgba(22, 163, 74, 0.06)", "stroke": "#86efac", "node_bg": "#f0fdf4", "node_border": "#16a34a", "text": "#15803d"},
    {"fill": "rgba(147, 51, 234, 0.06)", "stroke": "#d8b4fe", "node_bg": "#faf5ff", "node_border": "#9333ea", "text": "#7e22ce"},
    {"fill": "rgba(234, 88, 12, 0.06)", "stroke": "#fdba74", "node_bg": "#fff7ed", "node_border": "#ea580c", "text": "#c2410c"},
]


def _infer_cluster_theme(cluster_papers: list[dict[str, Any]], cluster_edges: list[dict[str, Any]]) -> str:
    """从簇内论文的研究问题/方法关键词与共用数据集自动提炼简洁流派名。"""
    combined = " ".join(
        f"{p.get('title', '')} {p.get('research_problem', '')} {p.get('core_method', '')}"
        for p in cluster_papers
    ).lower()
    theme_rules = [
        ("智能体记忆与强化学习", ("memory", "agentic", "记忆", "grpo", "reinforcement", "rl")),
        ("长程记忆管理", ("memory", "ltm", "stm", "记忆")),
        ("推理调度与 KV 优化", ("prefill", "kv-cache", "kv cache", "scheduling", "decode", "推理调度")),
        ("检索增强生成 (RAG)", ("retrieval", "rag", "retriever", "检索")),
        ("多智能体协作与提示优化", ("multi-agent", "prompt optimization", "credit assignment", "多智能体")),
        ("序列建模与注意力架构", ("transformer", "attention", "sequence transduction", "注意力")),
    ]
    for label, kws in theme_rules:
        hits = sum(1 for k in kws if k in combined)
        if hits >= 2 or (hits == 1 and len(kws) <= 4):
            return label

    ds_pool: list[str] = []
    for e in cluster_edges:
        for d in (e.get("breakdown") or {}).get("shared_datasets") or []:
            if d not in ds_pool:
                ds_pool.append(d)
    if ds_pool:
        return f"{ds_pool[0]} 相关技术簇"
    return f"{cluster_papers[0]['short_label']} 相关研究簇"


def _compute_clusters_and_node_roles(
    papers: list[dict[str, Any]],
    edges: list[dict[str, Any]],
) -> tuple[dict[int, dict[str, Any]], list[dict[str, Any]]]:
    """
    计算每个节点的加权中心度、角色定位（核心枢纽 / 关键节点 / 前沿探索 / 独立分支），
    并基于强亲疏边（strength >= 0.45）自动划分技术流派聚类簇。
    """
    raw_score: dict[int, float] = {p["id"]: 0.0 for p in papers}
    deg_count: dict[int, int] = {p["id"]: 0 for p in papers}
    in_degree: dict[int, int] = {p["id"]: 0 for p in papers}
    adj_strong: dict[int, set[int]] = {p["id"]: set() for p in papers}

    for e in edges:
        s, t = e["source_paper_id"], e["target_paper_id"]
        st = float(e.get("strength") or 0.0)
        if s in raw_score and t in raw_score:
            raw_score[s] += st
            raw_score[t] += st
            deg_count[s] += 1
            deg_count[t] += 1
            if e.get("is_directed"):
                in_degree[t] += 1
                raw_score[t] += 0.30
            if st >= 0.45:
                adj_strong[s].add(t)
                adj_strong[t].add(s)

    max_raw = max(raw_score.values()) if raw_score else 0.0
    papers_by_id = {p["id"]: p for p in papers}

    # 连通分量聚类（仅 >= 2 篇形成紧密流派簇）
    visited: set[int] = set()
    clusters: list[dict[str, Any]] = []
    node_cluster: dict[int, tuple[str, str, dict[str, str]]] = {}
    cluster_letters = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"

    for p in papers:
        pid = p["id"]
        if pid in visited or not adj_strong[pid]:
            continue
        comp: list[int] = []
        queue = [pid]
        visited.add(pid)
        while queue:
            cur = queue.pop(0)
            comp.append(cur)
            for nb in sorted(adj_strong[cur]):
                if nb not in visited:
                    visited.add(nb)
                    queue.append(nb)
        if len(comp) >= 2:
            c_idx = len(clusters)
            c_id = f"cluster_{c_idx + 1}"
            letter = cluster_letters[c_idx % len(cluster_letters)]
            palette = _CLUSTER_PALETTES[c_idx % len(_CLUSTER_PALETTES)]
            comp_set = set(comp)
            c_edges = [e for e in edges if e["source_paper_id"] in comp_set and e["target_paper_id"] in comp_set]
            avg_str = round(sum(float(e["strength"]) for e in c_edges) / len(c_edges), 2) if c_edges else 0.0
            theme = _infer_cluster_theme([papers_by_id[i] for i in comp], c_edges)
            c_name = f"流派簇 {letter}：{theme}"
            clusters.append(
                {
                    "id": c_id,
                    "name": c_name,
                    "theme": theme,
                    "paper_ids": sorted(comp),
                    "avg_strength": avg_str,
                    "palette": palette,
                }
            )
            for i in comp:
                node_cluster[i] = (c_id, c_name, palette)

    node_meta: dict[int, dict[str, Any]] = {}
    for p in papers:
        pid = p["id"]
        cent = round(raw_score[pid] / max_raw, 2) if max_raw > 0 else 0.0
        if deg_count[pid] == 0:
            role = "独立分支"
        elif (deg_count[pid] >= 2 and cent >= 0.75) or in_degree[pid] >= 2:
            role = "核心枢纽"
        elif cent >= 0.55:
            role = "关键节点"
        else:
            role = "关联分支"

        c_info = node_cluster.get(pid)
        node_meta[pid] = {
            "centrality": cent,
            "degree": deg_count[pid],
            "role_label": role,
            "cluster_id": c_info[0] if c_info else "",
            "cluster_name": c_info[1] if c_info else "独立分支",
            "cluster_palette": c_info[2] if c_info else None,
        }

    return node_meta, clusters


def rebuild_topic_graph(
    topic_id: int,
    use_llm: bool = True,
    min_strength: float = DEFAULT_MIN_STRENGTH,
    weights: dict[str, float] | None = None,
) -> dict[str, Any]:
    """
    两段式构建专题论文亲疏关系图并落库：
    - Step A: 确定性四维算分 + 核验证据抽取（离线必成功）
    - Step B: 候选边稀疏化裁剪 + 单批 LLM 语义定性（失败/无 Key 自动规则降级）
    - Step C: 事务落库，完整保留所有 is_manual = 1 的人工修正边
    """
    w = weights or DEFAULT_WEIGHTS
    ts = now_iso()

    with db_session() as conn:
        trow = conn.execute("SELECT id FROM topics WHERE id = ?", (topic_id,)).fetchone()
        if not trow:
            raise ValueError(f"专题不存在: id={topic_id}")

        papers, _ = _load_topic_papers(conn, topic_id)
        pids = [p["id"] for p in papers]
        papers_by_pid = {p["id"]: p for p in papers}
        pages_by_pid = _load_pages_for_papers(conn, pids)

        # 读取已锁定的人工边（正反向双向锁定）
        manual_rows = conn.execute(
            "SELECT source_paper_id, target_paper_id FROM paper_relations WHERE topic_id = ? AND is_manual = 1",
            (topic_id,),
        ).fetchall()
        locked_pairs: set[tuple[int, int]] = {
            (min(int(r["source_paper_id"]), int(r["target_paper_id"])), max(int(r["source_paper_id"]), int(r["target_paper_id"])))
            for r in manual_rows
        }

        if len(papers) < 2:
            conn.execute("DELETE FROM paper_relations WHERE topic_id = ? AND is_manual = 0", (topic_id,))
            return _build_graph_response(conn, topic_id)

        # Step A: 拼装结构化文本并批量计算两两相似度、数据集重合度与 References 引用
        method_texts: dict[int, str] = {}
        problem_texts: dict[int, str] = {}
        datasets_by_pid: dict[int, list[str]] = {}
        for p in papers:
            pid = p["id"]
            method_texts[pid] = " ".join(
                part for part in (p["core_method"], p["architecture"], p["innovation"]) if part
            ) or p["abstract"]
            problem_texts[pid] = " ".join(
                part for part in (p["research_problem"], p["motivation"]) if part
            ) or p["title"]
            datasets_by_pid[pid] = _extract_datasets_for_paper(p, pages_by_pid.get(pid, []))

        method_sims = _compute_pairwise_similarities(method_texts, pids)
        problem_sims = _compute_pairwise_similarities(problem_texts, pids)

        all_pairs: list[dict[str, Any]] = []
        for i in range(len(pids)):
            for j in range(i + 1, len(pids)):
                pa = papers[i]
                pb = papers[j]
                pair_key = (pa["id"], pb["id"])
                s_method = method_sims.get(pair_key, 0.0)
                s_problem = problem_sims.get(pair_key, 0.0)
                shared_ds, s_dataset = _dataset_jaccard(datasets_by_pid[pa["id"]], datasets_by_pid[pb["id"]])
                cite_hit, cite_dir, ev_page, ev_snippet = _scan_bidirectional_citation(pa, pb, pages_by_pid)

                # 语义相似度为主分（方法 55% + 问题 45%）+ 真实引用(+0.15)与共用数据集(+0.10)显式加分
                # 避免同期顶会论文因尚未互相引用而白白损失 20% 权重
                semantic_base = 0.55 * s_method + 0.45 * s_problem
                dataset_bonus = (0.06 + 0.04 * s_dataset) if shared_ds else 0.0
                citation_bonus = 0.15 if cite_hit else 0.0
                strength = semantic_base + dataset_bonus + citation_bonus
                if cite_hit:
                    strength = max(strength, CITATION_STRENGTH_FLOOR)
                strength = round(min(max(strength, 0.0), 1.0), 3)

                all_pairs.append(
                    {
                        "pair_key": pair_key,
                        "strength": strength,
                        "breakdown": {
                            "method_sim": round(s_method, 3),
                            "problem_sim": round(s_problem, 3),
                            "dataset_overlap": round(s_dataset, 3),
                            "shared_datasets": shared_ds,
                            "citation_hit": cite_hit,
                            "citation_dir": cite_dir,
                        },
                        "evidence_page": ev_page,
                        "evidence_snippet": ev_snippet,
                    }
                )

        # Step B: 稀疏裁剪 + 单批 LLM 定性（失败/无 Key 降级为规则定性）
        candidates = _sparsify_candidates(all_pairs, pids, min_strength=min_strength)
        llm_typed = _enrich_candidates_with_llm(candidates, papers_by_pid) if use_llm else {}

        # Step C: 清理旧自动边，跳过人工锁定的论文对，事务写入新自动边
        conn.execute("DELETE FROM paper_relations WHERE topic_id = ? AND is_manual = 0", (topic_id,))
        for cand in candidates:
            pair_key = cand["pair_key"]
            if pair_key in locked_pairs:
                continue

            pa = papers_by_pid[pair_key[0]]
            pb = papers_by_pid[pair_key[1]]
            bd = cand["breakdown"]

            typed = llm_typed.get(pair_key) or _fallback_classify_pair(
                pa=pa,
                pb=pb,
                method_sim=bd["method_sim"],
                problem_sim=bd["problem_sim"],
                shared_datasets=bd["shared_datasets"],
                citation_hit=bd["citation_hit"],
                citation_dir=bd["citation_dir"],
            )

            src_id = int(typed["source_paper_id"])
            tgt_id = int(typed["target_paper_id"])
            is_directed = 1 if typed["is_directed"] else 0
            if not is_directed:
                src_id, tgt_id = min(src_id, tgt_id), max(src_id, tgt_id)

            # 同步 citation_dir 相对最终 source/target 的语义方向，并落库立体双篇透视字段
            final_bd = dict(bd)
            if bd["citation_hit"]:
                if bd["citation_dir"] == "a_cites_b":
                    final_bd["citation_dir"] = "source_cites_target" if src_id == pa["id"] else "target_cites_source"
                elif bd["citation_dir"] == "b_cites_a":
                    final_bd["citation_dir"] = "source_cites_target" if src_id == pb["id"] else "target_cites_source"
            final_bd["perspective"] = _build_fallback_perspective(pa, pb, final_bd, typed)

            conn.execute(
                """
                INSERT OR REPLACE INTO paper_relations (
                    topic_id, source_paper_id, target_paper_id,
                    relation_category, relation_label, is_directed,
                    strength, breakdown_json, rationale,
                    evidence_page, evidence_snippet, is_manual,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)
                """,
                (
                    topic_id,
                    src_id,
                    tgt_id,
                    typed["relation_category"],
                    typed["relation_label"],
                    is_directed,
                    cand["strength"],
                    json.dumps(final_bd, ensure_ascii=False),
                    typed["rationale"],
                    cand["evidence_page"],
                    cand["evidence_snippet"],
                    ts,
                    ts,
                ),
            )

        return _build_graph_response(conn, topic_id)


# 兼容 pdf_parser.py 解析完成后的后台自动刷新调用（离线确定性快算，不阻塞解析流程）
def rebuild_topic_graphs(topic_id: int) -> dict[str, Any]:
    return rebuild_topic_graph(topic_id=topic_id, use_llm=False)


def _build_graph_response(conn, topic_id: int) -> dict[str, Any]:
    papers, skipped_count = _load_topic_papers(conn, topic_id)
    rows = conn.execute(
        """
        SELECT * FROM paper_relations
        WHERE topic_id = ?
        ORDER BY strength DESC, id ASC
        """,
        (topic_id,),
    ).fetchall()

    ready_ids = {p["id"] for p in papers}
    edges: list[dict[str, Any]] = []
    latest_updated = ""
    manual_count = 0
    citation_edge_count = 0
    dataset_edge_count = 0

    for r in rows:
        src_id = int(r["source_paper_id"])
        tgt_id = int(r["target_paper_id"])
        if src_id not in ready_ids or tgt_id not in ready_ids:
            continue
        bd = json_loads_safe(r["breakdown_json"], {})
        is_manual = bool(r["is_manual"])
        if is_manual:
            manual_count += 1
        if bd.get("citation_hit"):
            citation_edge_count += 1
        if bd.get("shared_datasets"):
            dataset_edge_count += 1
        if (r["updated_at"] or "") > latest_updated:
            latest_updated = r["updated_at"] or ""

        persp = bd.get("perspective") if isinstance(bd.get("perspective"), dict) else {}
        edges.append(
            {
                "id": int(r["id"]),
                "topic_id": int(r["topic_id"]),
                "source_paper_id": src_id,
                "target_paper_id": tgt_id,
                "relation_category": r["relation_category"] or "association",
                "relation_label": r["relation_label"] or "语义相关",
                "is_directed": bool(r["is_directed"]),
                "strength": round(float(r["strength"] or 0.0), 3),
                "breakdown": {
                    "method_sim": round(float(bd.get("method_sim", 0.0)), 3),
                    "problem_sim": round(float(bd.get("problem_sim", 0.0)), 3),
                    "dataset_overlap": round(float(bd.get("dataset_overlap", 0.0)), 3),
                    "shared_datasets": bd.get("shared_datasets") or [],
                    "citation_hit": bool(bd.get("citation_hit", False)),
                    "citation_dir": bd.get("citation_dir") or "none",
                },
                "perspective": {
                    "secondary_labels": persp.get("secondary_labels") or [],
                    "common_ground": persp.get("common_ground") or "",
                    "key_difference": persp.get("key_difference") or "",
                    "evolution_note": persp.get("evolution_note") or "",
                },
                "rationale": r["rationale"] or "",
                "evidence_page": r["evidence_page"],
                "evidence_snippet": r["evidence_snippet"] or "",
                "is_manual": is_manual,
                "created_at": r["created_at"],
                "updated_at": r["updated_at"],
            }
        )

    node_metrics, clusters = _compute_clusters_and_node_roles(papers, edges)

    nodes = [
        {
            "id": p["id"],
            "title": p["title"],
            "short_label": p["short_label"],
            "authors": p["authors"],
            "year": p["year"],
            "venue": p["venue"],
            "page_count": p["page_count"],
            "parse_status": p["parse_status"],
            "has_main_figure": p["has_main_figure"],
            "main_figure_url": p["main_figure_url"],
            "main_figure_page": p["main_figure_page"],
            "main_figure_label": p["main_figure_label"],
            "research_problem": p["research_problem"],
            "core_method": p["core_method"],
            "dataset": p["dataset"],
            "centrality": node_metrics[p["id"]]["centrality"],
            "degree": node_metrics[p["id"]]["degree"],
            "role_label": node_metrics[p["id"]]["role_label"],
            "cluster_id": node_metrics[p["id"]]["cluster_id"],
            "cluster_name": node_metrics[p["id"]]["cluster_name"],
            "cluster_palette": node_metrics[p["id"]]["cluster_palette"],
        }
        for p in papers
    ]

    return {
        "topic_id": topic_id,
        "nodes": nodes,
        "edges": edges,
        "clusters": clusters,
        "stats": {
            "node_count": len(nodes),
            "skipped_paper_count": skipped_count,
            "edge_count": len(edges),
            "cluster_count": len(clusters),
            "manual_edge_count": manual_count,
            "citation_edge_count": citation_edge_count,
            "dataset_edge_count": dataset_edge_count,
        },
        "meta": {
            "categories": RELATION_CATEGORIES,
            "standard_labels": STANDARD_RELATION_LABELS,
            "default_weights": DEFAULT_WEIGHTS,
            "default_min_strength": DEFAULT_MIN_STRENGTH,
            "llm_available": ai_client.is_configured,
        },
        "updated_at": latest_updated,
    }


def get_topic_graph(topic_id: int) -> dict[str, Any]:
    """读取专题亲疏关系图谱读缓存；若尚无边且已解析论文 >= 2 篇，则自动初始化一次离线确定性构建。"""
    need_init = False
    with db_session() as conn:
        trow = conn.execute("SELECT id FROM topics WHERE id = ?", (topic_id,)).fetchone()
        if not trow:
            raise ValueError(f"专题不存在: id={topic_id}")
        papers, _ = _load_topic_papers(conn, topic_id)
        if len(papers) >= 2:
            cnt = conn.execute(
                "SELECT COUNT(*) AS cnt FROM paper_relations WHERE topic_id = ?",
                (topic_id,),
            ).fetchone()["cnt"]
            if int(cnt) == 0:
                need_init = True
        if not need_init:
            return _build_graph_response(conn, topic_id)

    return rebuild_topic_graph(topic_id=topic_id, use_llm=False)


def _ensure_papers_in_topic(conn, topic_id: int, paper_ids: list[int]) -> None:
    papers, _ = _load_topic_papers(conn, topic_id)
    ready_ids = {p["id"] for p in papers}
    for pid in paper_ids:
        if pid not in ready_ids:
            raise ValueError(f"论文 id={pid} 不属于当前专题或尚未完成解析")


def create_paper_relation(
    topic_id: int,
    source_paper_id: int,
    target_paper_id: int,
    relation_category: str = "association",
    relation_label: str = "语义相关",
    is_directed: bool = False,
    strength: float = 0.75,
    rationale: str = "",
    evidence_page: int | None = None,
    evidence_snippet: str = "",
) -> dict[str, Any]:
    if source_paper_id == target_paper_id:
        raise ValueError("源论文与目标论文不能相同")
    if relation_category not in RELATION_CATEGORIES:
        raise ValueError(f"非法关系大类: {relation_category}")

    src_id, tgt_id = (source_paper_id, target_paper_id) if is_directed else (
        min(source_paper_id, target_paper_id),
        max(source_paper_id, target_paper_id),
    )
    ts = now_iso()

    with db_session() as conn:
        _ensure_papers_in_topic(conn, topic_id, [src_id, tgt_id])
        dup = conn.execute(
            """
            SELECT id FROM paper_relations
            WHERE topic_id = ?
              AND ((source_paper_id = ? AND target_paper_id = ?)
                OR (source_paper_id = ? AND target_paper_id = ?))
            """,
            (topic_id, src_id, tgt_id, tgt_id, src_id),
        ).fetchone()
        if dup:
            raise ValueError("这两篇论文之间已存在关系边，请直接点击该连线进行修正")

        breakdown = {
            "method_sim": 0.0,
            "problem_sim": 0.0,
            "dataset_overlap": 0.0,
            "shared_datasets": [],
            "citation_hit": relation_label == "背景引用",
            "citation_dir": "source_cites_target" if (is_directed and relation_label == "背景引用") else "none",
        }
        cur = conn.execute(
            """
            INSERT INTO paper_relations (
                topic_id, source_paper_id, target_paper_id,
                relation_category, relation_label, is_directed,
                strength, breakdown_json, rationale,
                evidence_page, evidence_snippet, is_manual,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
            """,
            (
                topic_id,
                src_id,
                tgt_id,
                relation_category,
                relation_label.strip()[:40] or "语义相关",
                1 if is_directed else 0,
                round(min(max(float(strength), 0.0), 1.0), 3),
                json.dumps(breakdown, ensure_ascii=False),
                rationale.strip(),
                evidence_page,
                evidence_snippet.strip(),
                ts,
                ts,
            ),
        )
        new_id = int(cur.lastrowid)
        graph = _build_graph_response(conn, topic_id)
        return {"id": new_id, "graph": graph}


def update_paper_relation(
    topic_id: int,
    relation_id: int,
    source_paper_id: int | None = None,
    target_paper_id: int | None = None,
    relation_category: str | None = None,
    relation_label: str | None = None,
    is_directed: bool | None = None,
    strength: float | None = None,
    rationale: str | None = None,
    evidence_page: int | None = None,
    evidence_snippet: str | None = None,
) -> dict[str, Any]:
    with db_session() as conn:
        row = conn.execute(
            "SELECT * FROM paper_relations WHERE id = ? AND topic_id = ?",
            (relation_id, topic_id),
        ).fetchone()
        if not row:
            raise ValueError("关系记录不存在")

        new_src = int(source_paper_id) if source_paper_id is not None else int(row["source_paper_id"])
        new_tgt = int(target_paper_id) if target_paper_id is not None else int(row["target_paper_id"])
        if new_src == new_tgt:
            raise ValueError("源论文与目标论文不能相同")

        new_directed = bool(is_directed) if is_directed is not None else bool(row["is_directed"])
        if not new_directed:
            new_src, new_tgt = min(new_src, new_tgt), max(new_src, new_tgt)

        new_cat = relation_category if relation_category is not None else row["relation_category"]
        if new_cat not in RELATION_CATEGORIES:
            raise ValueError(f"非法关系大类: {new_cat}")

        new_label = (relation_label.strip()[:40] if relation_label is not None else row["relation_label"]) or "语义相关"
        new_strength = (
            round(min(max(float(strength), 0.0), 1.0), 3)
            if strength is not None
            else float(row["strength"])
        )
        new_rationale = rationale.strip() if rationale is not None else row["rationale"]
        new_page = evidence_page if evidence_page is not None else row["evidence_page"]
        new_snippet = evidence_snippet.strip() if evidence_snippet is not None else row["evidence_snippet"]

        _ensure_papers_in_topic(conn, topic_id, [new_src, new_tgt])
        dup = conn.execute(
            """
            SELECT id FROM paper_relations
            WHERE topic_id = ? AND id != ?
              AND ((source_paper_id = ? AND target_paper_id = ?)
                OR (source_paper_id = ? AND target_paper_id = ?))
            """,
            (topic_id, relation_id, new_src, new_tgt, new_tgt, new_src),
        ).fetchone()
        if dup:
            raise ValueError("目标论文对已存在其他关系边")

        conn.execute(
            """
            UPDATE paper_relations
            SET source_paper_id = ?, target_paper_id = ?,
                relation_category = ?, relation_label = ?, is_directed = ?,
                strength = ?, rationale = ?, evidence_page = ?, evidence_snippet = ?,
                is_manual = 1, updated_at = ?
            WHERE id = ? AND topic_id = ?
            """,
            (
                new_src,
                new_tgt,
                new_cat,
                new_label,
                1 if new_directed else 0,
                new_strength,
                new_rationale,
                new_page,
                new_snippet,
                now_iso(),
                relation_id,
                topic_id,
            ),
        )
        graph = _build_graph_response(conn, topic_id)
        return {"id": relation_id, "graph": graph}


def delete_paper_relation(topic_id: int, relation_id: int) -> dict[str, Any]:
    with db_session() as conn:
        row = conn.execute(
            "SELECT id FROM paper_relations WHERE id = ? AND topic_id = ?",
            (relation_id, topic_id),
        ).fetchone()
        if not row:
            raise ValueError("关系记录不存在")
        conn.execute("DELETE FROM paper_relations WHERE id = ? AND topic_id = ?", (relation_id, topic_id))
        graph = _build_graph_response(conn, topic_id)
        return {"deleted": True, "id": relation_id, "graph": graph}
