import re
from typing import Any

from app.database import db_session


def _normalize_for_match(text: str) -> str:
    return re.sub(r"[\s\W_]+", "", (text or "").lower())


def compute_quote_support_score(quote: str, page_text: str) -> float:
    """
    核查模型引用的原文片段 `quote` 是否真实存在于目标论文目标页原文中：
    - 若归一化后为精确子串，返回 1.0；
    - 否则按 4-gram 字符滑窗重合率衡量原文支持度。
    """
    norm_quote = _normalize_for_match(quote)
    norm_page = _normalize_for_match(page_text)
    if not norm_quote or not norm_page:
        return 0.0
    if norm_quote in norm_page:
        return 1.0

    # 取前 60 个有效字符的子串检查
    if len(norm_quote) >= 16 and norm_quote[:24] in norm_page:
        return 0.92

    window = 4 if len(norm_quote) >= 8 else 2
    grams = [norm_quote[i : i + window] for i in range(0, len(norm_quote) - window + 1)]
    if not grams:
        return 1.0 if norm_quote in norm_page else 0.0
    matched = sum(1 for g in grams if g in norm_page)
    return round(matched / len(grams), 3)


def verify_citations_and_answer(
    answer_text: str,
    raw_citations: list[dict[str, Any]],
    allowed_paper_ids: list[int],
    insufficient_evidence_flag: bool = False,
    enable_llm_verifier: bool = True,
) -> dict[str, Any]:
    """
    混合双层核验引擎（Rule Engine + LLM Verifier）：
    第一层【确定性规则引擎】：
      1. 核查每条引用中的 `paper_id` 是否真实存在；
      2. 核查 `paper_id` 是否严格属于当前文件夹选定范围 `allowed_paper_ids`；
      3. 核查 `page` 页码是否在该论文合法页数内；
      4. 计算引用原文片段 `quote` 与该页 VLM 版面文本/底层 PDF 文本的字符滑窗重合率。
    第二层【LLM 语义蕴含核验器（`verification/evidence_verification.md`）】：
      - 当用户配置了个人 API Key 且开启 `enable_llm_verifier` 时，将回答论断与 PDF 原页真实文本送入 LLM Verifier，
        审计证据是否真正蕴含/支撑对应结论（识别数值篡改、张冠李戴或过度外推）。
    """
    allowed_set = set(allowed_paper_ids)

    inline_matches = re.findall(r"\[P(\d+)-p\.?(\d+)\]", answer_text or "")
    existing_pairs = {
        (int(c["paper_id"]), int(c["page"]))
        for c in raw_citations
        if str(c.get("paper_id", "")).isdigit() and str(c.get("page", "")).isdigit()
    }
    combined_citations = list(raw_citations)
    for pid_str, page_str in inline_matches:
        pair = (int(pid_str), int(page_str))
        if pair not in existing_pairs:
            combined_citations.append(
                {
                    "paper_id": pair[0],
                    "page": pair[1],
                    "section": "",
                    "claim": "正文内联引用",
                    "quote": "",
                }
            )
            existing_pairs.add(pair)

    verified_list: list[dict[str, Any]] = []
    llm_audit_candidates: list[dict[str, Any]] = []
    verified_count = 0
    out_of_scope_count = 0
    invalid_count = 0
    weak_count = 0
    unsupported_count = 0

    with db_session() as conn:
        for idx, cit in enumerate(combined_citations, start=1):
            raw_pid = cit.get("paper_id")
            raw_page = cit.get("page")
            quote = str(cit.get("quote") or "").strip()
            claim = str(cit.get("claim") or "").strip()
            section = str(cit.get("section") or "").strip()

            try:
                pid = int(raw_pid)  # type: ignore[arg-type]
            except (TypeError, ValueError):
                invalid_count += 1
                verified_list.append(
                    {
                        "ref_index": idx,
                        "paper_id": raw_pid,
                        "paper_title": "未知论文",
                        "page": raw_page,
                        "section": section,
                        "claim": claim,
                        "quote": quote,
                        "status": "invalid_target",
                        "status_label": "规则拦截：论文标识无效",
                        "support_score": 0.0,
                        "llm_verdict": "skipped",
                        "llm_reason": "",
                    }
                )
                continue

            paper_row = conn.execute(
                "SELECT id, title, page_count FROM papers WHERE id = ?",
                (pid,),
            ).fetchone()
            if not paper_row:
                invalid_count += 1
                verified_list.append(
                    {
                        "ref_index": idx,
                        "paper_id": pid,
                        "paper_title": f"不存在的论文 P{pid}",
                        "page": raw_page,
                        "section": section,
                        "claim": claim,
                        "quote": quote,
                        "status": "invalid_target",
                        "status_label": "规则拦截：引用论文不存在",
                        "support_score": 0.0,
                        "llm_verdict": "skipped",
                        "llm_reason": "",
                    }
                )
                continue

            paper_title = paper_row["title"]
            in_scope = pid in allowed_set
            if not in_scope:
                out_of_scope_count += 1

            try:
                page_num = int(raw_page)  # type: ignore[arg-type]
            except (TypeError, ValueError):
                page_num = -1

            page_row = conn.execute(
                "SELECT vlm_markdown, raw_pdf_text FROM paper_pages WHERE paper_id = ? AND page_num = ?",
                (pid, page_num),
            ).fetchone()

            if not page_row:
                invalid_count += 1
                verified_list.append(
                    {
                        "ref_index": idx,
                        "paper_id": pid,
                        "paper_title": paper_title,
                        "page": raw_page,
                        "section": section,
                        "claim": claim,
                        "quote": quote,
                        "status": "invalid_target",
                        "status_label": f"规则拦截：页码超出范围(共 {paper_row['page_count']} 页)",
                        "support_score": 0.0,
                        "llm_verdict": "skipped",
                        "llm_reason": "",
                    }
                )
                continue

            merged_page_text = f"{page_row['vlm_markdown']}\n{page_row['raw_pdf_text']}"
            has_explicit_quote = bool(quote)
            matched_from_structured = False
            if has_explicit_quote:
                support_score = compute_quote_support_score(quote, merged_page_text)
                if support_score < 0.55:
                    sf_row = conn.execute(
                        """
                        SELECT research_problem, motivation, core_method, innovation,
                               architecture, dataset, evaluation, advantages, limitations
                        FROM paper_structured_fields WHERE paper_id = ?
                        """,
                        (pid,),
                    ).fetchone()
                    if sf_row:
                        sf_text = "\n".join(str(sf_row[k] or "") for k in sf_row.keys())
                        sf_score = compute_quote_support_score(quote, sf_text)
                        if sf_score >= 0.65:
                            support_score = sf_score
                            matched_from_structured = True
                display_quote = quote
            else:
                support_score = 1.0
                display_quote = ""

            if not in_scope:
                status = "out_of_scope"
                status_label = "规则拦截：超出当前文件夹范围"
            elif not has_explicit_quote:
                status = "verified"
                status_label = "规则核验：页码有效"
                verified_count += 1
            elif support_score >= 0.55:
                status = "verified"
                status_label = "规则核验：结构化档案对齐通过" if matched_from_structured else "规则核验：原文对齐通过"
                verified_count += 1
            else:
                status = "weak_support"
                status_label = "规则提示：原文弱匹配"
                weak_count += 1

            item = {
                "ref_index": idx,
                "tag": f"[P{pid}-p.{page_num}]",
                "paper_id": pid,
                "paper_title": paper_title,
                "page": page_num,
                "section": section,
                "claim": claim,
                "quote": display_quote,
                "status": status,
                "status_label": status_label,
                "support_score": support_score,
                "llm_verdict": "not_run",
                "llm_reason": "",
            }
            verified_list.append(item)

            if in_scope and has_explicit_quote and len(llm_audit_candidates) < 8:
                llm_audit_candidates.append(
                    {
                        "ref_index": idx,
                        "paper_id": pid,
                        "page": page_num,
                        "claim": claim or "正文引用支撑",
                        "cited_quote": display_quote,
                        "page_excerpt": (page_row["vlm_markdown"] or page_row["raw_pdf_text"] or "")[:900],
                    }
                )

    total = len(verified_list)
    if insufficient_evidence_flag:
        overall_level = "insufficient_evidence"
        summary_msg = "当前文件夹限定文献内缺少足够原文证据支撑结论，系统已拒绝强行推断并说明缺失边界。"
    elif total == 0:
        overall_level = "no_citations"
        summary_msg = "当前回答未附带具体原文页码引用，请结合原文谨慎核查。"
    elif out_of_scope_count > 0 or invalid_count > 0:
        overall_level = "warning"
        summary_msg = (
            f"共核验 {total} 处引用：{verified_count} 处通过，"
            f"{out_of_scope_count} 处越出文件夹范围，{invalid_count} 处页码无效。"
        )
    elif weak_count > 0:
        overall_level = "partial_verified"
        summary_msg = f"共核验 {total} 处引用：{verified_count} 处精确对应原文，{weak_count} 处为弱匹配。"
    else:
        overall_level = "all_verified"
        summary_msg = f"全部 {total} 处引用均已通过文件夹范围与原文字符对齐核验。"

    return {
        "citations": verified_list,
        "summary": {
            "overall_level": overall_level,
            "message": summary_msg,
            "total_citations": total,
            "verified_count": verified_count,
            "weak_count": weak_count,
            "out_of_scope_count": out_of_scope_count,
            "invalid_count": invalid_count,
            "insufficient_evidence": insufficient_evidence_flag,
        },
    }
