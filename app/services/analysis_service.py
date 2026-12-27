import json
import re
from typing import Any, Iterator

from app.database import db_session, json_loads_safe, now_iso
from app.prompts import build_system_prompt, load_prompt_md
from app.services.ai_client import ai_client, parse_json_from_text
from app.services.notes_service import retrieve_relevant_notes
from app.services.retriever import resolve_scope_papers
from app.services.verifier import verify_citations_and_answer
from tools import execute_tool_call, get_paper_summary, search_paper_content


_TARGET_LANG_INSTRUCTIONS: dict[str, str] = {
    "auto": "自动识别源语言：英文译为符合学科规范的学术中文，中文译为地道英文学术论文表达",
    "zh": "统一译为符合中文计算机与自然科学写作规范的学术中文",
    "en": "统一译为地道、严谨的英文学术论文表达（Academic English）",
    "bilingual": "按自然句或段落输出『中英双语对照』（每段先保留整理断行后的原文，换行紧跟对应学术译文）",
}


def _format_coverage_manifest(coverage: dict[str, Any]) -> str:
    ready_lines = [
        f"- 已纳入：[P{p['id']}] 《{p['title']}》"
        for p in (coverage.get("ready_papers") or [])
    ]
    skipped_lines = [
        f"- 未纳入：[P{p['id']}] 《{p['title']}》（原因：解析状态为 {p.get('parse_status', '未就绪')}{'，' + p['parse_error'] if p.get('parse_error') else ''}）"
        for p in (coverage.get("skipped_papers") or [])
    ]
    parts = [
        f"目标请求共 {coverage.get('requested_count', 0)} 篇，已就绪纳入 {coverage.get('covered_count', 0)} 篇："
    ]
    parts.extend(ready_lines or ["- 暂无已就绪论文"])
    if skipped_lines:
        parts.extend(skipped_lines)
    return "\n".join(parts)


def _load_recent_qa_history_context(topic_id: int | None, ready_ids: list[int], limit: int = 3) -> str:
    with db_session() as conn:
        if topic_id is not None:
            rows = conn.execute(
                "SELECT question, answer, paper_ids_json FROM qa_history WHERE topic_id = ? ORDER BY id DESC LIMIT ?",
                (topic_id, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT question, answer, paper_ids_json FROM qa_history ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
    if not rows:
        return "（当前为首轮提问，无历史对话）"
    turns = []
    for idx, r in enumerate(reversed(rows), start=1):
        ans_short = re.sub(r"\s+", " ", (r["answer"] or "").strip())[:280]
        turns.append(f"[轮次 {idx}] 用户问：{r['question']} | 系统答摘要（关联论文 {r['paper_ids_json']}）：{ans_short}")
    return "\n".join(turns)


def translate_paper_selection(
    text: str,
    paper_id: int | None = None,
    page_num: int | None = None,
    target_lang: str = "auto",
) -> dict[str, Any]:
    """智能阅读功能：直接执行学术翻译（不检索文章正文或结构化字段）。"""
    clean_text = text.strip()
    paper_ctx = "直接学术翻译（无须检索全文）"
    if paper_id is not None:
        with db_session() as conn:
            row = conn.execute("SELECT title FROM papers WHERE id = ?", (paper_id,)).fetchone()
            if row and row["title"]:
                paper_ctx = f"《{row['title']}》" + (f" 第 {page_num} 页" if page_num else "")

    lang_instruction = _TARGET_LANG_INSTRUCTIONS.get(target_lang or "auto", _TARGET_LANG_INSTRUCTIONS["auto"])

    if not ai_client.is_configured:
        return {
            "mode": "fallback_no_key",
            "paper_context": paper_ctx,
            "source_text": clean_text,
            "translation": f"【未填个人 API Key · 本地演示提示】填入个人 API Key 后将按「{lang_instruction}」调用大模型翻译：\n{clean_text}",
            "key_terms": [],
            "sentence_notes": "点击右上角「API 设置」填入个人密钥即可启用实时学术翻译。",
        }

    prompt = load_prompt_md(
        "academic_translation.md",
        {
            "PAPER_CONTEXT": paper_ctx,
            "TARGET_LANG": lang_instruction,
            "SELECTED_TEXT": clean_text[:4000],
        },
    )
    raw_resp = ai_client.call_llm_chat(
        user_prompt=prompt,
        system_prompt=build_system_prompt(),
        temperature=0.1,
    )
    parsed = parse_json_from_text(raw_resp, default=None)
    if isinstance(parsed, dict) and parsed.get("translation"):
        return {
            "mode": "api",
            "paper_context": paper_ctx,
            "source_text": clean_text,
            "translation": str(parsed.get("translation") or ""),
            "key_terms": parsed.get("key_terms") or [],
            "sentence_notes": str(parsed.get("sentence_notes") or ""),
        }
    return {
        "mode": "api",
        "paper_context": paper_ctx,
        "source_text": clean_text,
        "translation": raw_resp,
        "key_terms": [],
        "sentence_notes": "",
    }


def _heuristic_plan_tools(
    question: str,
    ready_ids: list[int],
    focus_page: int | None,
    top_k: int,
) -> dict[str, Any]:
    """当未配置 API Key 或直球问答时的确定性工具规划（问答统一走 paper_qa.md 直答，保证原文检索不被空元素工具挤掉）。"""
    q_low = question.lower()
    # 问答框里无论询问术语译义、单页概括还是跨篇差异，均统一走 paper_qa.md 结合原文直接作答，
    # 避免把用户整句提问误送去翻译接口，或强行套入库抽 9 字段的重型模板。
    intent = "paper_qa"

    tool_calls: list[dict[str, Any]] = [
        {"tool": "get_paper_summary", "args": {"paper_ids": ready_ids}},
        {
            "tool": "search_paper_content",
            "args": {"query": question, "paper_ids": ready_ids, "top_k": top_k},
        },
    ]
    if focus_page is not None and len(ready_ids) == 1:
        tool_calls.append(
            {
                "tool": "get_paper_content",
                "args": {"paper_id": ready_ids[0], "page_num": focus_page},
            }
        )
    if any(w in q_low for w in ("公式", "推导", "图", "表", "主图", "figure", "table", "formula", "equation", "architecture")):
        for pid in ready_ids[:2]:
            tool_calls.append(
                {
                    "tool": "get_paper_element",
                    "args": {"paper_id": pid, "element_type": "all", "page_num": focus_page},
                }
            )
    return {
        "intent": intent,
        "reasoning": "基于问题语义自动匹配工具集（优先摘要 + 原文语义检索）",
        "tool_calls": tool_calls[:4],
    }


def _format_tool_output_for_prompt(tool_name: str, t_out: Any) -> str:
    """
    将工具输出压缩为高信息密度的纯文本/Markdown 证据块，替代臃肿的 indent=2 JSON 7000 字硬截断，
    确保多篇论文的摘要与高相关原文片段全部完整送入模型。
    """
    if tool_name == "get_paper_summary" and isinstance(t_out, list):
        if not t_out:
            return ""
        per_paper_budget = max(2200, min(6500, 18000 // max(1, len(t_out))))
        blocks: list[str] = []
        for rec in t_out:
            pid = rec.get("paper_id")
            evs = rec.get("field_evidences") or {}
            lines = [f"#### [P{pid}]《{rec.get('title', '')}》 ({rec.get('year', '')})"]
            for label, key in [
                ("研究问题", "research_problem"),
                ("研究动机", "motivation"),
                ("核心方法", "core_method"),
                ("创新点", "innovation"),
                ("模型架构", "architecture"),
                ("数据集", "dataset"),
                ("评价与结果", "evaluation"),
                ("优势", "advantages"),
                ("局限性", "limitations"),
            ]:
                val = str(rec.get(key) or "").strip()
                if not val or val in {"未提取", "未报告"}:
                    continue
                ev = evs.get(key) if isinstance(evs, dict) else None
                pg = f" [P{pid}-p.{ev['page']}]" if isinstance(ev, dict) and ev.get("page") else ""
                lines.append(f"- **{label}**{pg}：{val}")
            blocks.append("\n".join(lines)[:per_paper_budget])
        return "\n\n".join(blocks)

    if tool_name == "search_paper_content" and isinstance(t_out, list):
        if not t_out:
            return ""
        parts: list[str] = []
        used = 0
        for c in t_out:
            entry = (
                f"[P{c.get('paper_id')}《{c.get('paper_title', '')}》 | 第 {c.get('page_num')} 页 | "
                f"章节: {c.get('section', '')}]\n{c.get('content', '')}"
            )
            if used + len(entry) > 14000 and parts:
                break
            parts.append(entry)
            used += len(entry) + 2
        return "\n\n".join(parts)

    if tool_name == "get_paper_element" and isinstance(t_out, dict):
        elems = t_out.get("elements") or []
        main_fig = t_out.get("main_figure") or {}
        if not elems and not main_fig.get("caption"):
            return ""
        serialized = json.dumps(t_out, ensure_ascii=False)
        return serialized[:5000]

    serialized = json.dumps(t_out, ensure_ascii=False)
    return serialized[:9000]


def answer_scoped_question(
    question: str,
    scope_type: str = "topic",
    topic_id: int | None = None,
    paper_ids: list[int] | None = None,
    focus_page: int | None = None,
    include_notes: bool = False,
    top_k: int = 8,
) -> dict[str, Any]:
    """
    交互阶段：采用 Orchestrator + 6 标准工具 + 专用 Prompt 架构：
    1. 调用 `prompts/orchestrator.md` 理解上下文、识别意图并从 6 个工具中动态选择工具；
    2. 在当前文件夹限定范围内执行所选工具收集结构化摘要、原文、公式或图表；
    3. 根据意图调用对应专用 Prompt（`paper_qa.md` / `academic_translation.md` / `multi_paper_analysis.md`）；
    4. 通过确定性规则引擎校验引用真伪、文件夹范围与原文重合度。
    """
    coverage = resolve_scope_papers(scope_type, topic_id, paper_ids or [])
    ready_ids: list[int] = coverage["ready_paper_ids"]

    if not ready_ids:
        return {
            "question": question,
            "answer_markdown": "当前文件夹选定范围内尚无已完成解析的论文。请先上传并解析论文后再提问。",
            "mode": "empty_scope",
            "agent_trace": {"intent": "none", "tool_calls": []},
            "coverage": coverage,
            "citations": [],
            "verification": {
                "overall_level": "insufficient_evidence",
                "message": "选定范围内无可用已解析文献证据。",
                "total_citations": 0,
                "verified_count": 0,
                "weak_count": 0,
                "out_of_scope_count": 0,
                "invalid_count": 0,
                "insufficient_evidence": True,
            },
        }

    folder_name = "当前领域文件夹"
    if topic_id is not None:
        with db_session() as conn:
            t_row = conn.execute("SELECT name FROM topics WHERE id = ?", (topic_id,)).fetchone()
            if t_row:
                folder_name = t_row["name"]

    papers_brief = "\n".join(
        f"- [P{p['id']}] 《{p['title']}》 ({p['year'] or '年份未知'})"
        for p in coverage["ready_papers"]
    )
    focus_ctx = f"paper_ids={ready_ids}, focus_page={focus_page or '未指定'}"
    recent_history = _load_recent_qa_history_context(topic_id, ready_ids)

    plan = _heuristic_plan_tools(question, ready_ids, focus_page, top_k)
    plan["need_retrieval"] = True
    plan["need_notes"] = bool(include_notes)
    plan["need_visual_detail"] = False

    # 已配置 API Key 时，统一交由 Orchestrator Agent 做意图识别、是否需要检索与工具编排决策（不再靠关键词硬规则筛选）
    if ai_client.is_configured:
        try:
            orch_prompt = load_prompt_md(
                "orchestrator.md",
                {
                    "FOLDER_NAME": folder_name,
                    "SCOPE_TYPE": scope_type,
                    "FOCUS_CONTEXT": focus_ctx,
                    "FOLDER_PAPERS_BRIEF": papers_brief,
                    "RECENT_HISTORY": recent_history,
                    "USER_QUERY": question,
                },
            )
            orch_raw = ai_client.call_llm_chat(
                user_prompt=orch_prompt,
                system_prompt=build_system_prompt(),
                temperature=0.0,
            )
            parsed_orch = parse_json_from_text(orch_raw, default=None)
            if isinstance(parsed_orch, dict):
                if parsed_orch.get("needs_clarification") and str(parsed_orch.get("clarification_question") or "").strip():
                    clarify_q = str(parsed_orch["clarification_question"]).strip()
                    return {
                        "question": question,
                        "answer_markdown": f"为确保精准定位文献范围，请补充说明：{clarify_q}",
                        "mode": "clarification",
                        "agent_trace": {
                            "intent": str(parsed_orch.get("intent") or "clarification"),
                            "reasoning": str(parsed_orch.get("reasoning") or "需要用户澄清目标范围"),
                            "prompt_used": "orchestrator.md",
                            "tool_calls": [],
                        },
                        "coverage": coverage,
                        "matched_notes": [],
                        "citations": [],
                        "verification": {
                            "overall_level": "not_applicable",
                            "message": "主控路由检测到指代或范围存在歧义，等待补充说明。",
                            "total_citations": 0,
                            "verified_count": 0,
                            "weak_count": 0,
                            "out_of_scope_count": 0,
                            "invalid_count": 0,
                            "insufficient_evidence": False,
                        },
                    }
                raw_target_pids = parsed_orch.get("target_paper_ids")
                if isinstance(raw_target_pids, list):
                    scoped_targets = [int(x) for x in raw_target_pids if str(x).isdigit() and int(x) in ready_ids]
                    if scoped_targets:
                        ready_ids = scoped_targets

                orch_intent = str(parsed_orch.get("intent") or plan["intent"]).strip()
                raw_tool_calls = parsed_orch.get("tool_calls") if isinstance(parsed_orch.get("tool_calls"), list) else None
                need_retrieval_raw = parsed_orch.get("need_retrieval")
                if isinstance(need_retrieval_raw, bool):
                    need_retrieval = need_retrieval_raw
                else:
                    need_retrieval = orch_intent not in {"direct_translation", "general_qa"}

                if orch_intent in {"direct_translation", "general_qa"} or (not need_retrieval):
                    need_retrieval = False
                    resolved_tool_calls: list[dict[str, Any]] = []
                else:
                    resolved_tool_calls = (raw_tool_calls[:4] if raw_tool_calls is not None else plan["tool_calls"])

                plan = {
                    "intent": orch_intent,
                    "reasoning": str(parsed_orch.get("reasoning") or ""),
                    "need_retrieval": need_retrieval,
                    "need_notes": bool(include_notes) and bool(parsed_orch.get("need_notes", need_retrieval)),
                    "need_visual_detail": bool(parsed_orch.get("need_visual_detail", False)) if need_retrieval else False,
                    "tool_calls": resolved_tool_calls,
                }
        except Exception:
            pass

    # 免检索直通分支（由 Agent 判定为纯翻译/文本改写或通用知识问答时，完全跳过全文检索、笔记检索与原文核验）
    if ai_client.is_configured and not plan.get("need_retrieval", True):
        direct_intent = plan["intent"]
        if direct_intent == "direct_translation":
            trans_res = translate_paper_selection(text=question, paper_id=None, page_num=None, target_lang="auto")
            answer_md = trans_res.get("translation") or ""
            terms = trans_res.get("key_terms") or []
            if terms:
                terms_md = "\n".join(f"- **{t.get('term', '')}**：{t.get('explanation', '')}" for t in terms if t.get("term"))
                if terms_md:
                    answer_md = f"{answer_md}\n\n### 专业术语\n{terms_md}"
            prompt_used = "academic_translation.md"
        else:
            direct_prompt = (
                "请直接、准确、清晰地回答用户的问题。无需强行引用论文库或编造文献出处。\n\n"
                f"近期对话上下文（仅供参考）：\n{recent_history}\n\n"
                f"用户问题：\n{question}"
            )
            answer_md = ai_client.call_llm_chat(
                user_prompt=direct_prompt,
                system_prompt=build_system_prompt(),
                temperature=0.2,
            )
            prompt_used = "direct_llm"

        agent_trace = {
            "intent": direct_intent,
            "need_retrieval": False,
            "reasoning": plan.get("reasoning") or "Agent 判断无需检索论文库，直接响应",
            "prompt_used": prompt_used,
            "tool_calls": [],
        }
        verification_summary = {
            "overall_level": "not_applicable",
            "message": "本次回答由 Agent 判断无需检索论文原文，已直接作答。",
            "total_citations": 0,
            "verified_count": 0,
            "weak_count": 0,
            "out_of_scope_count": 0,
            "invalid_count": 0,
            "insufficient_evidence": False,
        }
        with db_session() as conn:
            conn.execute(
                """
                INSERT INTO qa_history (
                    topic_id, scope_type, paper_ids_json, question, answer,
                    agent_trace_json, citations_json, verification_summary_json,
                    coverage_json, mode, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    topic_id,
                    scope_type,
                    json.dumps([]),
                    question,
                    answer_md,
                    json.dumps(agent_trace, ensure_ascii=False),
                    json.dumps([], ensure_ascii=False),
                    json.dumps(verification_summary, ensure_ascii=False),
                    json.dumps(coverage, ensure_ascii=False),
                    "api_direct",
                    now_iso(),
                ),
            )
        return {
            "question": question,
            "answer_markdown": answer_md,
            "mode": "api_direct",
            "agent_trace": agent_trace,
            "coverage": coverage,
            "matched_notes": [],
            "citations": [],
            "verification": verification_summary,
        }

    # 执行 Agent 选中的标准工具
    valid_tool_names = {
        "search_papers",
        "get_paper_metadata",
        "get_paper_content",
        "search_paper_content",
        "get_paper_element",
        "get_paper_summary",
    }
    executed_traces: list[dict[str, Any]] = []
    evidence_blocks: list[str] = []
    retrieved_chunks_for_fallback: list[dict[str, Any]] = []

    for call_spec in plan["tool_calls"]:
        t_name = str(call_spec.get("tool") or "")
        t_args = call_spec.get("args") if isinstance(call_spec.get("args"), dict) else {}
        if t_name not in valid_tool_names:
            continue
        try:
            t_out = execute_tool_call(
                tool_name=t_name,
                args=t_args,
                folder_id=topic_id,
                allowed_paper_ids=ready_ids,
            )
            if t_name == "search_paper_content" and isinstance(t_out, list):
                retrieved_chunks_for_fallback.extend(t_out)
            executed_traces.append(
                {
                    "tool": t_name,
                    "args": t_args,
                }
            )
            formatted = _format_tool_output_for_prompt(t_name, t_out)
            if formatted:
                evidence_blocks.append(f"### 工具 `{t_name}` 返回结果：\n{formatted}")
        except Exception as exc:
            executed_traces.append({"tool": t_name, "args": t_args, "error": str(exc)})

    # 仅当 Agent 要求检索但所有已规划工具均未拿到任何有效证据块时，才做一次安全兜底检索
    if not evidence_blocks:
        retrieved_chunks_for_fallback = search_paper_content(
            allowed_paper_ids=ready_ids,
            query=question,
            paper_ids=ready_ids,
            top_k=top_k,
        )
        if retrieved_chunks_for_fallback:
            evidence_blocks.append(
                "### 工具 `search_paper_content` 补充检索片段：\n"
                + json.dumps(retrieved_chunks_for_fallback, ensure_ascii=False, indent=2)[:6000]
            )

    # 按需 VLM 睁眼看图：由 Orchestrator Agent 自主决定 need_visual_detail
    if ai_client.is_configured and plan.get("need_visual_detail"):
        target_vlm_page: tuple[int, int] | None = None
        if focus_page is not None and len(ready_ids) == 1:
            target_vlm_page = (ready_ids[0], int(focus_page))
        else:
            for tr in executed_traces:
                args = tr.get("args") or {}
                if tr.get("tool") in {"get_paper_element", "get_paper_content"} and args.get("paper_id") and args.get("page_num"):
                    target_vlm_page = (int(args["paper_id"]), int(args["page_num"]))
                    break
            if target_vlm_page is None and retrieved_chunks_for_fallback:
                top_c = retrieved_chunks_for_fallback[0]
                target_vlm_page = (int(top_c["paper_id"]), int(top_c["page_num"]))
        if target_vlm_page:
            from app.services.pdf_parser import ensure_page_vlm_parsed

            vlm_page = ensure_page_vlm_parsed(target_vlm_page[0], target_vlm_page[1])
            if vlm_page and (vlm_page.get("vlm_markdown") or vlm_page.get("figures_tables") or vlm_page.get("formulas")):
                executed_traces.append(
                    {
                        "tool": "on_demand_vlm_page",
                        "args": {"paper_id": target_vlm_page[0], "page_num": target_vlm_page[1], "cached": vlm_page.get("cached", False)},
                    }
                )
                vlm_snippet = (
                    f"[P{target_vlm_page[0]}-p.{target_vlm_page[1]} 高清视觉精读（表格/公式/图表）]\n"
                    f"{(vlm_page.get('vlm_markdown') or '')[:4500]}"
                )
                evidence_blocks.append(f"### 按需视觉精读结果：\n{vlm_snippet}")

    matched_notes: list[dict[str, Any]] = []
    if plan.get("need_notes"):
        matched_notes = retrieve_relevant_notes(
            query=question,
            topic_id=topic_id,
            paper_ids=ready_ids if scope_type != "topic" else None,
            top_k=4,
        )
        if matched_notes:
            notes_text = "\n\n".join(
                f"- [个人笔记 N{n['id']}《{n['title']}》 | {n['source_label']}]：{n['content_markdown'][:800]}"
                for n in matched_notes
            )
            evidence_blocks.append(f"### 关联个人笔记参考：\n{notes_text[:4000]}")

    intent = plan["intent"]
    prompt_file_used = "paper_qa.md"

    agent_trace = {
        "intent": intent,
        "need_retrieval": True,
        "reasoning": plan["reasoning"],
        "prompt_used": prompt_file_used,
        "tool_calls": executed_traces,
    }

    mode = "api" if ai_client.is_configured else "fallback_no_key"
    insufficient_flag = False
    answer_md = ""
    raw_citations: list[dict[str, Any]] = []

    if ai_client.is_configured:
        qa_prompt = load_prompt_md(
            "paper_qa.md",
            {
                "RECENT_HISTORY": recent_history,
                "USER_QUERY": question,
                "TOOL_EVIDENCE_CONTEXT": "\n\n".join(evidence_blocks)[:28000],
            },
        )
        llm_raw = ai_client.call_llm_chat(user_prompt=qa_prompt, system_prompt=build_system_prompt())
        parsed = parse_json_from_text(llm_raw, default=None)
        if isinstance(parsed, dict) and parsed.get("answer_markdown"):
            insufficient_flag = bool(parsed.get("insufficient_evidence", False))
            answer_md = str(parsed["answer_markdown"])
            raw_citations = parsed.get("citations") or []
        else:
            answer_md = llm_raw
    else:
        if intent == "paper_summary" and len(ready_ids) == 1:
            summaries = get_paper_summary(allowed_paper_ids=ready_ids, paper_ids=ready_ids)
            rec = summaries[0]
            evs = rec["field_evidences"] or {}
            first_ev = next((v for v in evs.values() if isinstance(v, dict) and v.get("page") and v.get("quote")), None)
            p_ref = first_ev["page"] if first_ev else 1
            answer_md = (
                "> **[当前未填个人 API Key · 缓存结构化总结直出]**\n\n"
                f"{rec['summary_markdown']} `[P{rec['paper_id']}-p.{p_ref}]`"
            )
            if first_ev:
                raw_citations.append(
                    {
                        "paper_id": rec["paper_id"],
                        "page": p_ref,
                        "section": first_ev.get("section", ""),
                        "claim": "论文结构化摘要证据",
                        "quote": first_ev["quote"],
                    }
                )
        elif not retrieved_chunks_for_fallback or retrieved_chunks_for_fallback[0]["score"] < 0.03:
            insufficient_flag = True
            answer_md = (
                "> **[当前未填个人 API Key · 本地核查模式]**\n\n"
                "在当前文件夹选定文献范围内未检索到高度匹配的原文证据（证据不足），系统拒绝强行推断。\n\n"
                "建议更换学术关键词，或在右上角填入个人 API Key 启用 `deepseek-v4.1-flash-1214` 深度推理。"
            )
        else:
            lines = [
                "> **[当前未填个人 API Key · 本地工具检索直出模式]**（填入个人 Key 后自动启用大模型方法/公式/图表深度问答）\n",
                f"针对问题 **「{question}」**，Orchestrator 调度工具在 **{len(ready_ids)}** 篇论文中定位到如下原文依据：\n",
            ]
            for c in retrieved_chunks_for_fallback[: min(5, len(retrieved_chunks_for_fallback))]:
                pid = c["paper_id"]
                pno = c["page_num"]
                snippet = c["content"][:220].replace("\n", " ")
                lines.append(f"- **《{c['paper_title']}》**（章节：`{c['section']}`）：{snippet} `[P{pid}-p.{pno}]`")
                raw_citations.append(
                    {
                        "paper_id": pid,
                        "page": pno,
                        "section": c["section"],
                        "claim": f"来自《{c['paper_title']}》第 {pno} 页的相关原文片段",
                        "quote": c["content"][:180],
                    }
                )
            answer_md = "\n".join(lines)

    verified = verify_citations_and_answer(
        answer_text=answer_md,
        raw_citations=raw_citations,
        allowed_paper_ids=ready_ids,
        insufficient_evidence_flag=insufficient_flag,
    )

    with db_session() as conn:
        conn.execute(
            """
            INSERT INTO qa_history (
                topic_id, scope_type, paper_ids_json, question, answer,
                agent_trace_json, citations_json, verification_summary_json,
                coverage_json, mode, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                topic_id,
                scope_type,
                json.dumps(ready_ids),
                question,
                answer_md,
                json.dumps(agent_trace, ensure_ascii=False),
                json.dumps(verified["citations"], ensure_ascii=False),
                json.dumps(verified["summary"], ensure_ascii=False),
                json.dumps(coverage, ensure_ascii=False),
                mode,
                now_iso(),
            ),
        )

    return {
        "question": question,
        "answer_markdown": answer_md,
        "mode": mode,
        "agent_trace": agent_trace,
        "coverage": coverage,
        "matched_notes": matched_notes,
        "citations": verified["citations"],
        "verification": verified["summary"],
    }


def _local_comparability_check(records: list[dict[str, Any]]) -> dict[str, Any]:
    """基于统一字段 `Dataset` 与 `Evaluation` 检查多篇论文的实验结果横向可比性。"""
    generic_stopwords = {
        "the", "and", "for", "with", "from", "that", "this", "are", "was", "were", "our",
        "we", "evaluated", "evaluate", "framework", "model", "models", "method", "methods",
        "dataset", "datasets", "benchmark", "benchmarks", "corpus", "using", "used", "based",
        "baseline", "baselines", "trained", "training", "gpu", "gpus", "outperforms", "outperform",
        "results", "result", "table", "figure", "paper", "task", "tasks", "metric", "metrics",
        "score", "scores", "performance", "experiments", "experimental", "memtree",
        "数据集", "基准", "实验", "使用", "采用", "评估", "指标", "方法", "模型", "结果", "对比",
    }

    dataset_sets: list[set[str]] = []
    metric_sets: list[set[str]] = []

    for rec in records:
        ds_raw = rec["dataset"]
        ev_raw = rec["evaluation"]
        if ds_raw not in {"未报告", "未提取"}:
            proper_nouns = {
                t.lower()
                for t in re.findall(r"\b[A-Z][A-Za-z0-9\-]{2,}\b", ds_raw)
                if t.lower() not in generic_stopwords and not re.fullmatch(r"a\d+", t.lower())
            }
            if not proper_nouns:
                proper_nouns = {
                    t.lower()
                    for t in re.findall(r"[A-Za-z0-9\-]{3,}|[\u4e00-\u9fff]{2,}", ds_raw)
                    if t.lower() not in generic_stopwords
                }
            dataset_sets.append(proper_nouns)
        if ev_raw not in {"未报告", "未提取"}:
            mt_tokens = {
                t.lower()
                for t in re.findall(r"\b(?:F1|BLEU|ROUGE|EM|Accuracy|Recall|Precision|Pass@1|Exact\s+Match)\b|[\u4e00-\u9fff]{2,}", ev_raw, re.IGNORECASE)
                if t.lower() not in generic_stopwords
            }
            if not mt_tokens:
                mt_tokens = {
                    t.lower()
                    for t in re.findall(r"[A-Za-z0-9\-]{2,}|[\u4e00-\u9fff]{2,}", ev_raw)
                    if t.lower() not in generic_stopwords
                }
            metric_sets.append(mt_tokens)

    shared_ds = sorted(set.intersection(*dataset_sets))[:6] if len(dataset_sets) >= 2 else []
    shared_mt = sorted(set.intersection(*metric_sets))[:6] if len(metric_sets) >= 2 else []
    comparable = bool(shared_ds and shared_mt and len(dataset_sets) == len(records))

    if len(records) < 2:
        analysis = "当前仅包含 1 篇已解析论文，至少需要 2 篇论文才能评估实验横向可比性。"
    elif comparable:
        analysis = f"各篇论文均报告了评测数据，且存在共同数据集词元（{', '.join(shared_ds)}）与指标词元（{', '.join(shared_mt)}），对比数值时仍建议核对具体测试划分与基座模型。"
    else:
        analysis = "各篇论文采用的评测数据集（Dataset）或评价指标（Evaluation）不完全一致，实验分数不可直接做简单高低排名，应结合各自任务边界独立分析。"

    return {
        "is_directly_comparable": comparable,
        "shared_datasets": shared_ds,
        "shared_metrics": shared_mt,
        "analysis": analysis,
    }


def _field_ref_tag(rec: dict[str, Any], field_key: str) -> str:
    ev = (rec.get("field_evidences") or {}).get(field_key)
    if isinstance(ev, dict) and isinstance(ev.get("page"), int) and ev["page"] >= 1:
        return f" [P{rec['paper_id']}-p.{ev['page']}]"
    return ""


def _compact_field(val: str | None, fallback: str = "原文未明确报告", max_len: int = 120) -> str:
    text = re.sub(r"\s+", " ", (val or "").strip())
    if not text or text in {"未提取", "未报告", "无"}:
        return fallback
    return text if len(text) <= max_len else text[: max_len - 1] + "…"


def _build_local_judgment_cards(
    records: list[dict[str, Any]],
    comparability: dict[str, Any],
) -> dict[str, Any]:
    """
    基于各篇论文已核验的 9 大结构化字段，在离线无 API Key 或 LLM 子块缺失时，
    生成准确、零编造、带页码溯源的 4 维结构化对比判断卡（其中实验可比性裁决复用 comparability）。
    """
    if not records:
        return {
            "core_divergences": [],
            "tradeoffs_and_selection": [],
            "gaps_and_complementarity": {
                "common_gaps": [],
                "complementary_opportunities": [],
            },
        }

    # 1. 核心分歧点（围绕研究问题、核心方法路线、评测口径 3 个真实维度对齐立场）
    core_divergences = [
        {
            "dimension": "研究问题与切入动机",
            "summary": (
                "各篇论文针对的痛点边界与问题建模重点存在差异，以下按每篇已提取的研究问题对齐立场："
                if len(records) >= 2
                else "当前仅纳入 1 篇论文，建议至少选择 2 篇论文以识别跨论文核心分歧。"
            ),
            "paper_positions": [
                {
                    "paper_id": r["paper_id"],
                    "stance": f"{_compact_field(r.get('research_problem'), max_len=110)}{_field_ref_tag(r, 'research_problem')}",
                }
                for r in records
            ],
        },
        {
            "dimension": "核心方法与架构路线",
            "summary": "不同工作在核心机制、模型结构或创新切入点上采取了各自的技术路线：",
            "paper_positions": [
                {
                    "paper_id": r["paper_id"],
                    "stance": f"{_compact_field(r.get('core_method') or r.get('architecture'), max_len=115)}{_field_ref_tag(r, 'core_method')}",
                }
                for r in records
            ],
        },
        {
            "dimension": "评测基准与指标口径",
            "summary": (
                f"检测到共同数据集（{', '.join(comparability.get('shared_datasets') or [])}）与共同指标（{', '.join(comparability.get('shared_metrics') or [])}），但仍需核对实验划分与基座规模。"
                if comparability.get("is_directly_comparable")
                else "各篇论文在数据集或评价指标上存在口径差异，横向对比需区分各自评测条件："
            ),
            "paper_positions": [
                {
                    "paper_id": r["paper_id"],
                    "stance": f"数据集：{_compact_field(r.get('dataset'), max_len=60)}；评估：{_compact_field(r.get('evaluation'), max_len=70)}{_field_ref_tag(r, 'evaluation')}",
                }
                for r in records
            ],
        },
    ]

    # 2. 优劣权衡与选型建议（严格基于 research_problem / advantages / limitations）
    tradeoffs_and_selection = []
    for r in records:
        tradeoffs_and_selection.append(
            {
                "paper_id": r["paper_id"],
                "paper_title": r["title"],
                "best_for": _compact_field(r.get("research_problem"), fallback="需结合论文任务边界确认", max_len=95),
                "gains": f"{_compact_field(r.get('advantages') or r.get('innovation'), max_len=110)}{_field_ref_tag(r, 'advantages')}",
                "costs": f"{_compact_field(r.get('limitations'), max_len=110)}{_field_ref_tag(r, 'limitations')}",
            }
        )

    # 3. 共性空白与互补机会（仅陈述真实提取到的局限，不臆造未验证的互补关系）
    common_gaps = []
    for r in records:
        lim = _compact_field(r.get("limitations"), fallback="", max_len=130)
        if lim:
            common_gaps.append(f"《{r['title']}》：{lim}{_field_ref_tag(r, 'limitations')}")
    if not common_gaps:
        common_gaps.append("所选论文的局限性字段均未在原文中明确提取，建议展开底表或阅读器进一步核对。")

    complementary_opportunities = []
    if len(records) >= 2:
        shared_ds = comparability.get("shared_datasets") or []
        if shared_ds:
            complementary_opportunities.append(
                f"所选论文在 {', '.join(shared_ds[:4])} 上存在共同评测基准，可在同一基准下开展机制组合或消融对比（配置 API Key 后可由大模型进一步推理细粒度方法互补路径）。"
            )
        else:
            complementary_opportunities.append(
                "当前为本地确定性提炼模式，尚未检测到直接的跨篇互补实证；配置个人 API Key 后将结合全文证据深度推理 A 的方法是否可补足 B 的局限。"
            )
    else:
        complementary_opportunities.append("至少纳入 2 篇已解析论文后，才能交叉比对方法与局限之间的互补机会。")

    return {
        "core_divergences": core_divergences,
        "tradeoffs_and_selection": tradeoffs_and_selection,
        "gaps_and_complementarity": {
            "common_gaps": common_gaps,
            "complementary_opportunities": complementary_opportunities,
        },
    }


def _sanitize_short_tags(items: Any, max_len: int = 24) -> list[str]:
    """清洗 shared_datasets / shared_metrics，剔除带长解释或声明'口径不同/不可比'的伪标签。"""
    if not isinstance(items, list):
        return []
    bad_kw = ("口径不同", "不可比", "不一致", "无法直接", "不同", "none", "无")
    cleaned: list[str] = []
    seen: set[str] = set()
    for raw in items:
        s = re.sub(r"\s+", " ", str(raw or "")).strip()
        if not s:
            continue
        low = s.lower()
        if any(k in low for k in bad_kw):
            continue
        # 去掉末尾括号补充说明（如 "F1 (仅部分基准)" -> "F1"）
        s = re.sub(r"\s*[（(][^）)]{6,}[）)]\s*$", "", s).strip()
        if not s or len(s) > max_len:
            continue
        key = s.lower()
        if key not in seen:
            seen.add(key)
            cleaned.append(s)
    return cleaned[:6]


def _normalize_judgment_cards(
    raw_cards: Any,
    fallback_cards: dict[str, Any],
    records: list[dict[str, Any]],
) -> dict[str, Any]:
    """严格校验并规范化 LLM 输出的 judgment_cards，过滤非法字段与越界 paper_id，缺失子块精准回退。"""
    if not isinstance(raw_cards, dict):
        return fallback_cards

    valid_by_id = {int(r["paper_id"]): r["title"] for r in records}

    # 1. core_divergences
    norm_divs = []
    raw_divs = raw_cards.get("core_divergences")
    if isinstance(raw_divs, list):
        for item in raw_divs:
            if not isinstance(item, dict):
                continue
            dim = str(item.get("dimension") or "").strip()
            summary = str(item.get("summary") or "").strip()
            if not dim or not summary:
                continue
            positions = []
            for pos in item.get("paper_positions") or []:
                if not isinstance(pos, dict):
                    continue
                try:
                    pid = int(pos.get("paper_id"))
                except (TypeError, ValueError):
                    continue
                stance = str(pos.get("stance") or "").strip()
                if pid in valid_by_id and stance:
                    positions.append({"paper_id": pid, "stance": stance})
            norm_divs.append(
                {
                    "dimension": dim,
                    "summary": summary,
                    "paper_positions": positions,
                }
            )
    if not norm_divs:
        norm_divs = fallback_cards["core_divergences"]

    # 2. tradeoffs_and_selection
    norm_tradeoffs = []
    raw_to = raw_cards.get("tradeoffs_and_selection")
    if isinstance(raw_to, list):
        seen_pids: set[int] = set()
        for item in raw_to:
            if not isinstance(item, dict):
                continue
            try:
                pid = int(item.get("paper_id"))
            except (TypeError, ValueError):
                continue
            if pid not in valid_by_id or pid in seen_pids:
                continue
            best_for = str(item.get("best_for") or "").strip()
            gains = str(item.get("gains") or "").strip()
            costs = str(item.get("costs") or "").strip()
            if not (best_for or gains or costs):
                continue
            seen_pids.add(pid)
            norm_tradeoffs.append(
                {
                    "paper_id": pid,
                    "paper_title": str(item.get("paper_title") or valid_by_id[pid]).strip(),
                    "best_for": best_for or "需结合任务边界确认",
                    "gains": gains or "原文未明确报告",
                    "costs": costs or "原文未明确报告",
                }
            )
    if not norm_tradeoffs:
        norm_tradeoffs = fallback_cards["tradeoffs_and_selection"]

    # 3. gaps_and_complementarity
    raw_gc = raw_cards.get("gaps_and_complementarity")
    fb_gc = fallback_cards["gaps_and_complementarity"]
    if isinstance(raw_gc, dict):
        common_gaps = [str(x).strip() for x in (raw_gc.get("common_gaps") or []) if str(x).strip()]
        comp_opps = [str(x).strip() for x in (raw_gc.get("complementary_opportunities") or []) if str(x).strip()]
        norm_gc = {
            "common_gaps": common_gaps or fb_gc["common_gaps"],
            "complementary_opportunities": comp_opps or fb_gc["complementary_opportunities"],
        }
    else:
        norm_gc = fb_gc

    return {
        "core_divergences": norm_divs,
        "tradeoffs_and_selection": norm_tradeoffs,
        "gaps_and_complementarity": norm_gc,
    }


def run_cross_paper_comparison(
    scope_type: str = "topic",
    topic_id: int | None = None,
    paper_ids: list[int] | None = None,
    focus_aspect: str = "基于9大统一语义字段全面比较研究问题、核心方法、模型架构、实验可比性、优势与局限性",
    force_refresh: bool = False,
) -> dict[str, Any]:
    """
    核心创新亮点：基于 9 大统一语义字段与原文证据链的跨论文智能分析。
    1. 通过 `get_paper_summary` 全量逐篇读取目标论文的 9 大统一语义字段与原文证据链；
    2. 通过 `search_paper_content` 跨篇多样性补充召回原文片段；
    3. 调用 `prompts/multi_paper_analysis.md` 执行实验可比性审计与研究脉络梳理；
    4. 通过规则引擎核验所有原文页码引用。
    """
    coverage = resolve_scope_papers(scope_type, topic_id, paper_ids or [])
    ready_ids: list[int] = coverage["ready_paper_ids"]

    if not ready_ids:
        return {
            "focus_aspect": focus_aspect,
            "mode": "empty_scope",
            "cached": False,
            "coverage": coverage,
            "experimental_comparability": {
                "is_directly_comparable": False,
                "shared_datasets": [],
                "shared_metrics": [],
                "analysis": "当前文件夹选定范围暂无已解析论文。",
            },
            "judgment_cards": {
                "core_divergences": [],
                "tradeoffs_and_selection": [],
                "gaps_and_complementarity": {
                    "common_gaps": [],
                    "complementary_opportunities": [],
                },
            },
            "comparison_rows": [],
            "synthesis_markdown": "当前文件夹内尚无已完成解析的论文，请先上传并解析至少 2 篇文献。",
            "citations": [],
            "verification": {
                "overall_level": "insufficient_evidence",
                "message": "无可用已解析文献。",
                "total_citations": 0,
                "verified_count": 0,
                "weak_count": 0,
                "out_of_scope_count": 0,
                "invalid_count": 0,
                "insufficient_evidence": True,
            },
        }

    # 持久化读缓存：同论文集 + 同重点 + 同模式 + 底层论文未更新时直接秒开
    mode = "api" if ai_client.is_configured else "fallback_no_key"
    import hashlib

    with db_session() as conn:
        placeholders = ",".join("?" for _ in ready_ids)
        u_rows = conn.execute(
            f"SELECT id, updated_at FROM papers WHERE id IN ({placeholders}) ORDER BY id ASC",
            ready_ids,
        ).fetchall()
        version_sig = "|".join(f"{r['id']}:{r['updated_at']}" for r in u_rows)
        cache_key = hashlib.sha256(
            f"{topic_id}:{sorted(ready_ids)}:{focus_aspect.strip()}:{mode}:{version_sig}".encode("utf-8")
        ).hexdigest()[:32]
        if not force_refresh:
            c_row = conn.execute(
                "SELECT result_json FROM comparison_cache WHERE cache_key = ?",
                (cache_key,),
            ).fetchone()
            if c_row and c_row["result_json"]:
                cached_res = json_loads_safe(c_row["result_json"], None)
                if isinstance(cached_res, dict) and "judgment_cards" in cached_res:
                    cached_res["cached"] = True
                    return cached_res

    records = get_paper_summary(allowed_paper_ids=ready_ids, paper_ids=ready_ids)
    # 若用户未输入自定义对比重点（使用默认泛化描述），执行“核心方法机制 + 主实验表与局限”双路精准补搜
    is_default_focus = focus_aspect.startswith("基于9大统一语义字段全面比较")
    if is_default_focus:
        method_chunks = search_paper_content(
            allowed_paper_ids=ready_ids,
            query="core methodology architecture algorithm objective training mechanism 核心方法架构与训练机制",
            paper_ids=ready_ids,
            top_k=max(4, len(ready_ids) * 2),
        )
        exp_chunks = search_paper_content(
            allowed_paper_ids=ready_ids,
            query="main experimental results benchmark dataset table ablation limitations 主实验结果数据集消融与局限性",
            paper_ids=ready_ids,
            top_k=max(4, len(ready_ids) * 2),
        )
        seen_cids: set[int] = set()
        extra_chunks = []
        for ch in method_chunks + exp_chunks:
            cid = ch.get("chunk_id")
            if cid not in seen_cids:
                seen_cids.add(cid)
                extra_chunks.append(ch)
    else:
        extra_chunks = search_paper_content(
            allowed_paper_ids=ready_ids,
            query=focus_aspect,
            paper_ids=ready_ids,
            top_k=max(8, len(ready_ids) * 2),
        )

    # 构建完整的 9 大统一语义字段对比行 + 原句级证据链
    comparison_rows = []
    fallback_citations = []
    for rec in records:
        pid = rec["paper_id"]
        evs = rec["field_evidences"] or {}
        page_refs = sorted(
            {
                int(v["page"])
                for v in evs.values()
                if isinstance(v, dict) and isinstance(v.get("page"), int) and v.get("page")
            }
        )
        comparison_rows.append(
            {
                "paper_id": pid,
                "paper_title": rec["title"],
                "year": rec["year"],
                "has_main_figure": rec["has_main_figure"],
                "main_figure_url": rec["main_figure_url"],
                "main_figure_page": rec["main_figure_page"],
                "research_problem": rec["research_problem"],
                "motivation": rec["motivation"],
                "core_method": rec["core_method"],
                "innovation": rec["innovation"],
                "architecture": rec["architecture"],
                "dataset": rec["dataset"],
                "evaluation": rec["evaluation"],
                "advantages": rec["advantages"],
                "limitations": rec["limitations"],
                "field_evidences": evs,
                "key_page_refs": page_refs or [1],
            }
        )
        for field_label, f_key in [("核心方法", "core_method"), ("评测结果", "evaluation"), ("局限性", "limitations")]:
            ev = evs.get(f_key)
            if isinstance(ev, dict) and ev.get("page") and ev.get("quote"):
                fallback_citations.append(
                    {
                        "paper_id": pid,
                        "page": ev["page"],
                        "section": ev.get("section", ""),
                        "claim": f"《{rec['title']}》的{field_label}",
                        "quote": ev["quote"],
                    }
                )

    mode = "api" if ai_client.is_configured else "fallback_no_key"
    comparability = _local_comparability_check(records)
    fallback_judgment_cards = _build_local_judgment_cards(records, comparability)
    judgment_cards = fallback_judgment_cards
    raw_citations = fallback_citations
    insufficient_flag = False

    if ai_client.is_configured:
        all_structured_payload = json.dumps(records, ensure_ascii=False, indent=2)
        extra_chunks_payload = "\n\n".join(
            f"[论文 P{c['paper_id']}《{c['paper_title']}》 | 第 {c['page_num']} 页 | 章节: {c['section']}]\n{c['content']}"
            for c in extra_chunks
        )
        prompt = load_prompt_md(
            "multi_paper_analysis.md",
            {
                "FOCUS_ASPECT": focus_aspect,
                "COVERAGE_MANIFEST": _format_coverage_manifest(coverage),
                "ALL_STRUCTURED_PAYLOAD": all_structured_payload,
                "EXTRA_CHUNKS_PAYLOAD": extra_chunks_payload,
            },
        )
        llm_raw = ai_client.call_llm_chat(user_prompt=prompt, system_prompt=build_system_prompt())
        parsed = parse_json_from_text(llm_raw, default=None)
        if isinstance(parsed, dict):
            insufficient_flag = bool(parsed.get("insufficient_evidence", False))
            if isinstance(parsed.get("experimental_comparability"), dict):
                comparability = dict(parsed["experimental_comparability"])
                comparability["shared_datasets"] = _sanitize_short_tags(comparability.get("shared_datasets"))
                comparability["shared_metrics"] = _sanitize_short_tags(comparability.get("shared_metrics"))
                fallback_judgment_cards = _build_local_judgment_cards(records, comparability)
            judgment_cards = _normalize_judgment_cards(
                parsed.get("judgment_cards"),
                fallback_judgment_cards,
                records,
            )
            synthesis_md = str(parsed.get("synthesis_markdown") or llm_raw)
            raw_citations = parsed.get("citations") or fallback_citations
        else:
            synthesis_md = llm_raw
    else:
        bullet_lines = [
            "> **[当前未填个人 API Key · 9 大统一语义字段本地聚合模式]**（填入个人 Key 后将调用 `multi_paper_analysis.md` 生成深度机制对比与选型推理）\n",
            f"本次联合分析已 100% 覆盖文件夹内 **{len(records)}/{coverage['requested_count']}** 篇论文。\n",
            "### 跨论文研究脉络与优劣势概览",
        ]
        for row in comparison_rows:
            first_ref = row["key_page_refs"][0] if row["key_page_refs"] else 1
            bullet_lines.append(
                f"- **《{row['paper_title']}》**：针对 *{row['research_problem'][:90]}*，提出 *{row['core_method'][:100]}*；"
                f"评测集为 `{row['dataset'][:60]}`；局限性在于 *{row['limitations'][:90]}* `[P{row['paper_id']}-p.{first_ref}]`"
            )
        bullet_lines.append(f"\n### 实验可比性审计结论\n{comparability['analysis']}")
        synthesis_md = "\n".join(bullet_lines)

    # 将判断卡文本与综述正文一并送入核验引擎，确保判断卡中所有 [P论文ID-p.页码] 均受核验
    combined_verify_text = synthesis_md + "\n" + json.dumps(judgment_cards, ensure_ascii=False)
    verified = verify_citations_and_answer(
        answer_text=combined_verify_text,
        raw_citations=raw_citations,
        allowed_paper_ids=ready_ids,
        insufficient_evidence_flag=insufficient_flag,
    )

    result_payload = {
        "focus_aspect": focus_aspect,
        "mode": mode,
        "cached": False,
        "coverage": coverage,
        "experimental_comparability": comparability,
        "judgment_cards": judgment_cards,
        "comparison_rows": comparison_rows,
        "synthesis_markdown": synthesis_md,
        "citations": verified["citations"],
        "verification": verified["summary"],
    }
    try:
        with db_session() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO comparison_cache (cache_key, topic_id, result_json, updated_at)
                VALUES (?, ?, ?, ?)
                """,
                (cache_key, topic_id, json.dumps(result_payload, ensure_ascii=False), now_iso()),
            )
    except Exception:
        pass
    return result_payload


def _pick_best_page_quote(raw_page_text: str, claim_text: str, max_len: int = 220) -> str:
    """在页面原文中按词元重叠度挑选与论断最相关的片段，避免直接截到页眉或标题。"""
    clean = re.sub(r"\s+", " ", raw_page_text or "").strip()
    if not clean:
        return ""
    if len(clean) <= max_len:
        return clean
    tokens = set(re.findall(r"[a-z0-9]{3,}|[\u4e00-\u9fff]{2,}", (claim_text or "").lower()))
    # 按句号/换行切分成候选窗口
    sentences = [s.strip() for s in re.split(r"(?<=[.!?。！？])\s+", clean) if len(s.strip()) >= 20]
    if not sentences or not tokens:
        return clean[:max_len]
    best_score = -1
    best_idx = 0
    for idx, sent in enumerate(sentences):
        window = " ".join(sentences[idx : idx + 2])
        w_low = window.lower()
        score = sum(1 for t in tokens if t in w_low)
        if score > best_score:
            best_score = score
            best_idx = idx
    return " ".join(sentences[best_idx : best_idx + 2])[:max_len]


def _extract_stream_citations(
    answer_md: str,
    retrieved_chunks: list[dict[str, Any]],
    allowed_paper_ids: list[int],
) -> list[dict[str, Any]]:
    """从流式生成的 Markdown 正文引用标记 `[P1-p.3]` 中提取真实论断与该页最相关原文摘录。"""
    refs: list[tuple[int, int, str]] = []
    seen: set[tuple[int, int]] = set()
    text = answer_md or ""
    for m in re.finditer(r"\[P(\d+)-p\.?(\d+)\]", text):
        pid, page = int(m.group(1)), int(m.group(2))
        if (pid, page) in seen:
            continue
        seen.add((pid, page))
        # 提取引用标记前的一句核心论断作为 claim
        before = text[max(0, m.start() - 160) : m.start()]
        before_clean = re.sub(r"[#>*`\n]+", " ", before).strip()
        parts = [p.strip() for p in re.split(r"[。！？.!?；;]", before_clean) if p.strip()]
        claim = (parts[-1] if parts else before_clean)[-90:].strip(" ：:，,")
        refs.append((pid, page, claim))

    chunk_by_key: dict[tuple[int, int], list[dict[str, Any]]] = {}
    for c in retrieved_chunks or []:
        key = (int(c.get("paper_id") or 0), int(c.get("page_num") or 0))
        chunk_by_key.setdefault(key, []).append(c)

    citations: list[dict[str, Any]] = []
    if refs:
        with db_session() as conn:
            for pid, page, claim in refs[:10]:
                c_list = chunk_by_key.get((pid, page)) or []
                quote = ""
                section = ""
                if c_list:
                    combined = " ".join(str(c.get("content") or "") for c in c_list)
                    quote = _pick_best_page_quote(combined, claim, max_len=220)
                    section = str(c_list[0].get("section") or "")
                elif pid in allowed_paper_ids:
                    row = conn.execute(
                        "SELECT raw_pdf_text FROM paper_pages WHERE paper_id = ? AND page_num = ?",
                        (pid, page),
                    ).fetchone()
                    if row and row["raw_pdf_text"]:
                        quote = _pick_best_page_quote(row["raw_pdf_text"], claim, max_len=220)
                citations.append(
                    {
                        "paper_id": pid,
                        "page": page,
                        "section": section,
                        "claim": claim or f"第 {page} 页原文依据",
                        "quote": quote,
                    }
                )
    elif retrieved_chunks:
        for c in retrieved_chunks[:3]:
            citations.append(
                {
                    "paper_id": int(c["paper_id"]),
                    "page": int(c["page_num"]),
                    "section": str(c.get("section") or ""),
                    "claim": f"来自《{c.get('paper_title', '')}》第 {c['page_num']} 页的相关内容",
                    "quote": str(c.get("content") or "")[:220],
                }
            )
    return citations


def stream_translate_paper_selection(
    text: str,
    paper_id: int | None = None,
    page_num: int | None = None,
    target_lang: str = "auto",
) -> Iterator[dict[str, Any]]:
    """SSE 流式学术翻译：直接流式输出干净译文，不检索文章正文。"""
    clean_text = text.strip()
    if not ai_client.is_configured:
        res = translate_paper_selection(text=clean_text, paper_id=paper_id, page_num=page_num, target_lang=target_lang)
        yield {"event": "delta", "data": {"text": res.get("translation") or ""}}
        yield {"event": "done", "data": res}
        return

    paper_ctx = "直接学术翻译（无须检索全文）"
    if paper_id is not None:
        with db_session() as conn:
            row = conn.execute("SELECT title FROM papers WHERE id = ?", (paper_id,)).fetchone()
            if row and row["title"]:
                paper_ctx = f"《{row['title']}》" + (f" 第 {page_num} 页" if page_num else "")

    lang_instruction = _TARGET_LANG_INSTRUCTIONS.get(target_lang or "auto", _TARGET_LANG_INSTRUCTIONS["auto"])
    yield {"event": "status", "data": {"message": "正在生成学术译文…"}}

    stream_prompt = (
        "请作为严谨的学术翻译专家，将下方文本忠实、地道地翻译。\n"
        f"- 翻译要求：{lang_instruction}\n"
        f"- 所属领域参考：{paper_ctx}\n"
        "- 完整保留公式（LaTeX）、变量符号、引用编号与数值；直接输出最终译文，不要输出 JSON，不要添加多余开场白。\n\n"
        f"待翻译原文：\n{clean_text[:4000]}"
    )

    chunks: list[str] = []
    for piece in ai_client.call_llm_chat_stream(
        user_prompt=stream_prompt,
        system_prompt=build_system_prompt(),
        temperature=0.1,
    ):
        chunks.append(piece)
        yield {"event": "delta", "data": {"text": piece}}

    full_translation = "".join(chunks).strip()
    yield {
        "event": "done",
        "data": {
            "mode": "api",
            "paper_context": paper_ctx,
            "source_text": clean_text,
            "translation": full_translation,
            "key_terms": [],
            "sentence_notes": "",
        },
    }


def stream_scoped_question(
    question: str,
    scope_type: str = "topic",
    topic_id: int | None = None,
    paper_ids: list[int] | None = None,
    focus_page: int | None = None,
    include_notes: bool = False,
    reset_history: bool = False,
    top_k: int = 8,
) -> Iterator[dict[str, Any]]:
    """SSE 流式问答：Orchestrator Agent 自主决定是否检索，再逐字流式输出 Markdown 正文，结束后附带核验出处。"""
    coverage = resolve_scope_papers(scope_type, topic_id, paper_ids or [])
    ready_ids: list[int] = coverage["ready_paper_ids"]

    if not ai_client.is_configured or not ready_ids:
        res = answer_scoped_question(
            question=question,
            scope_type=scope_type,
            topic_id=topic_id,
            paper_ids=paper_ids,
            focus_page=focus_page,
            include_notes=include_notes,
            top_k=top_k,
        )
        yield {"event": "delta", "data": {"text": res.get("answer_markdown") or ""}}
        yield {"event": "done", "data": res}
        return

    folder_name = "当前专题"
    if topic_id is not None:
        with db_session() as conn:
            t_row = conn.execute("SELECT name FROM topics WHERE id = ?", (topic_id,)).fetchone()
            if t_row:
                folder_name = t_row["name"]

    papers_brief = "\n".join(
        f"- [P{p['id']}] 《{p['title']}》 ({p['year'] or '年份未知'})"
        for p in coverage["ready_papers"]
    )
    focus_ctx = f"paper_ids={ready_ids}, focus_page={focus_page or '未指定'}"
    recent_history = (
        "（当前为新开启的对话，无历史上下文）"
        if reset_history
        else _load_recent_qa_history_context(topic_id, ready_ids)
    )

    yield {"event": "status", "data": {"message": "正在理解问题意图与检索需求…"}}

    plan = _heuristic_plan_tools(question, ready_ids, focus_page, top_k)
    plan["need_retrieval"] = True
    plan["need_notes"] = bool(include_notes)
    plan["need_visual_detail"] = False

    try:
        orch_prompt = load_prompt_md(
            "orchestrator.md",
            {
                "FOLDER_NAME": folder_name,
                "SCOPE_TYPE": scope_type,
                "FOCUS_CONTEXT": focus_ctx,
                "FOLDER_PAPERS_BRIEF": papers_brief,
                "RECENT_HISTORY": recent_history,
                "USER_QUERY": question,
            },
        )
        orch_raw = ai_client.call_llm_chat(
            user_prompt=orch_prompt,
            system_prompt=build_system_prompt(),
            temperature=0.0,
        )
        parsed_orch = parse_json_from_text(orch_raw, default=None)
        if isinstance(parsed_orch, dict):
            if parsed_orch.get("needs_clarification") and str(parsed_orch.get("clarification_question") or "").strip():
                clarify_q = str(parsed_orch["clarification_question"]).strip()
                answer_md = f"为确保精准定位文献范围，请补充说明：{clarify_q}"
                payload = {
                    "question": question,
                    "answer_markdown": answer_md,
                    "mode": "clarification",
                    "agent_trace": {
                        "intent": str(parsed_orch.get("intent") or "clarification"),
                        "need_retrieval": False,
                        "reasoning": str(parsed_orch.get("reasoning") or "需要用户澄清目标范围"),
                        "prompt_used": "orchestrator.md",
                        "tool_calls": [],
                    },
                    "coverage": coverage,
                    "matched_notes": [],
                    "citations": [],
                    "verification": {
                        "overall_level": "not_applicable",
                        "message": "主控路由检测到指代或范围存在歧义，等待补充说明。",
                        "total_citations": 0,
                        "verified_count": 0,
                        "weak_count": 0,
                        "out_of_scope_count": 0,
                        "invalid_count": 0,
                        "insufficient_evidence": False,
                    },
                }
                yield {"event": "delta", "data": {"text": answer_md}}
                yield {"event": "done", "data": payload}
                return

            raw_target_pids = parsed_orch.get("target_paper_ids")
            if isinstance(raw_target_pids, list):
                scoped_targets = [int(x) for x in raw_target_pids if str(x).isdigit() and int(x) in ready_ids]
                if scoped_targets:
                    ready_ids = scoped_targets

            orch_intent = str(parsed_orch.get("intent") or plan["intent"]).strip()
            raw_tool_calls = parsed_orch.get("tool_calls") if isinstance(parsed_orch.get("tool_calls"), list) else None
            need_retrieval_raw = parsed_orch.get("need_retrieval")
            if isinstance(need_retrieval_raw, bool):
                need_retrieval = need_retrieval_raw
            else:
                need_retrieval = orch_intent not in {"direct_translation", "general_qa"}

            if orch_intent in {"direct_translation", "general_qa"} or (not need_retrieval):
                need_retrieval = False
                resolved_tool_calls: list[dict[str, Any]] = []
            else:
                resolved_tool_calls = raw_tool_calls[:4] if raw_tool_calls is not None else plan["tool_calls"]

            plan = {
                "intent": orch_intent,
                "reasoning": str(parsed_orch.get("reasoning") or ""),
                "need_retrieval": need_retrieval,
                "need_notes": bool(include_notes) and bool(parsed_orch.get("need_notes", need_retrieval)),
                "need_visual_detail": bool(parsed_orch.get("need_visual_detail", False)) if need_retrieval else False,
                "tool_calls": resolved_tool_calls,
            }
    except Exception:
        pass

    # 分支 A：Agent 判定免检索（直接翻译 / 通用知识直答）
    if not plan.get("need_retrieval", True):
        direct_intent = plan["intent"]
        if direct_intent == "direct_translation":
            yield {"event": "status", "data": {"message": "无需检索论文，正在直接翻译…"}}
            stream_prompt = (
                "请作为严谨的学术翻译专家，直接忠实、地道地翻译用户的文本。"
                "保留公式（LaTeX）、变量符号、引用编号与数值；直接输出译文，不要输出 JSON。\n\n"
                f"用户请求：\n{question}"
            )
            prompt_used = "academic_translation.md"
            temp = 0.1
        else:
            yield {"event": "status", "data": {"message": "无需检索论文，正在直接生成回答…"}}
            stream_prompt = (
                "请直接、准确、清晰地使用 Markdown 回答用户的问题。无需强行引用论文库或编造文献出处。\n\n"
                f"近期对话上下文（仅供参考）：\n{recent_history}\n\n"
                f"用户问题：\n{question}"
            )
            prompt_used = "direct_llm"
            temp = 0.2

        chunks: list[str] = []
        for piece in ai_client.call_llm_chat_stream(
            user_prompt=stream_prompt,
            system_prompt=build_system_prompt(),
            temperature=temp,
        ):
            chunks.append(piece)
            yield {"event": "delta", "data": {"text": piece}}

        answer_md = "".join(chunks).strip()
        agent_trace = {
            "intent": direct_intent,
            "need_retrieval": False,
            "reasoning": plan.get("reasoning") or "Agent 判断无需检索论文库，直接响应",
            "prompt_used": prompt_used,
            "tool_calls": [],
        }
        verification_summary = {
            "overall_level": "not_applicable",
            "message": "本次回答由 Agent 判断无需检索论文原文，已直接作答。",
            "total_citations": 0,
            "verified_count": 0,
            "weak_count": 0,
            "out_of_scope_count": 0,
            "invalid_count": 0,
            "insufficient_evidence": False,
        }
        with db_session() as conn:
            conn.execute(
                """
                INSERT INTO qa_history (
                    topic_id, scope_type, paper_ids_json, question, answer,
                    agent_trace_json, citations_json, verification_summary_json,
                    coverage_json, mode, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    topic_id,
                    scope_type,
                    json.dumps([]),
                    question,
                    answer_md,
                    json.dumps(agent_trace, ensure_ascii=False),
                    json.dumps([], ensure_ascii=False),
                    json.dumps(verification_summary, ensure_ascii=False),
                    json.dumps(coverage, ensure_ascii=False),
                    "api_direct",
                    now_iso(),
                ),
            )
        yield {
            "event": "done",
            "data": {
                "question": question,
                "answer_markdown": answer_md,
                "mode": "api_direct",
                "agent_trace": agent_trace,
                "coverage": coverage,
                "matched_notes": [],
                "citations": [],
                "verification": verification_summary,
            },
        }
        return

    # 分支 B：Agent 判定需要按需检索论文证据
    yield {"event": "status", "data": {"message": "正在按需检索论文内容与依据…"}}
    valid_tool_names = {
        "search_papers",
        "get_paper_metadata",
        "get_paper_content",
        "search_paper_content",
        "get_paper_element",
        "get_paper_summary",
    }
    executed_traces: list[dict[str, Any]] = []
    evidence_blocks: list[str] = []
    retrieved_chunks: list[dict[str, Any]] = []

    for call_spec in plan["tool_calls"]:
        t_name = str(call_spec.get("tool") or "")
        t_args = call_spec.get("args") if isinstance(call_spec.get("args"), dict) else {}
        if t_name not in valid_tool_names:
            continue
        try:
            t_out = execute_tool_call(
                tool_name=t_name,
                args=t_args,
                folder_id=topic_id,
                allowed_paper_ids=ready_ids,
            )
            if t_name == "search_paper_content" and isinstance(t_out, list):
                retrieved_chunks.extend(t_out)
            executed_traces.append({"tool": t_name, "args": t_args})
            formatted = _format_tool_output_for_prompt(t_name, t_out)
            if formatted:
                evidence_blocks.append(f"### 工具 `{t_name}` 返回结果：\n{formatted}")
        except Exception as exc:
            executed_traces.append({"tool": t_name, "args": t_args, "error": str(exc)})

    if not evidence_blocks:
        retrieved_chunks = search_paper_content(
            allowed_paper_ids=ready_ids,
            query=question,
            paper_ids=ready_ids,
            top_k=top_k,
        )
        if retrieved_chunks:
            evidence_blocks.append(
                "### 工具 `search_paper_content` 补充检索片段：\n"
                + json.dumps(retrieved_chunks, ensure_ascii=False, indent=2)[:6000]
            )

    if plan.get("need_visual_detail"):
        yield {"event": "status", "data": {"message": "正在结合页面图表/公式进行视觉精读…"}}
        target_vlm_page: tuple[int, int] | None = None
        if focus_page is not None and len(ready_ids) == 1:
            target_vlm_page = (ready_ids[0], int(focus_page))
        else:
            for tr in executed_traces:
                args = tr.get("args") or {}
                if tr.get("tool") in {"get_paper_element", "get_paper_content"} and args.get("paper_id") and args.get("page_num"):
                    target_vlm_page = (int(args["paper_id"]), int(args["page_num"]))
                    break
            if target_vlm_page is None and retrieved_chunks:
                top_c = retrieved_chunks[0]
                target_vlm_page = (int(top_c["paper_id"]), int(top_c["page_num"]))
        if target_vlm_page:
            from app.services.pdf_parser import ensure_page_vlm_parsed

            vlm_page = ensure_page_vlm_parsed(target_vlm_page[0], target_vlm_page[1])
            if vlm_page and (vlm_page.get("vlm_markdown") or vlm_page.get("figures_tables") or vlm_page.get("formulas")):
                executed_traces.append(
                    {
                        "tool": "on_demand_vlm_page",
                        "args": {"paper_id": target_vlm_page[0], "page_num": target_vlm_page[1], "cached": vlm_page.get("cached", False)},
                    }
                )
                vlm_snippet = (
                    f"[P{target_vlm_page[0]}-p.{target_vlm_page[1]} 高清视觉精读（表格/公式/图表）]\n"
                    f"{(vlm_page.get('vlm_markdown') or '')[:4500]}"
                )
                evidence_blocks.append(f"### 按需视觉精读结果：\n{vlm_snippet}")

    matched_notes: list[dict[str, Any]] = []
    if plan.get("need_notes"):
        matched_notes = retrieve_relevant_notes(
            query=question,
            topic_id=topic_id,
            paper_ids=ready_ids if scope_type != "topic" else None,
            top_k=4,
        )
        if matched_notes:
            notes_text = "\n\n".join(
                f"- [个人笔记 N{n['id']}《{n['title']}》 | {n['source_label']}]：{n['content_markdown'][:800]}"
                for n in matched_notes
            )
            evidence_blocks.append(f"### 关联个人笔记参考：\n{notes_text[:4000]}")

    yield {"event": "status", "data": {"message": "已获取原文依据，正在生成回答…"}}

    stream_qa_prompt = (
        "请严格基于下方提供的论文原文证据回答用户问题。\n"
        "- 直接输出清晰、结构化的 **Markdown** 正文，**禁止输出 JSON 代码块**；\n"
        "- 称呼论文时请使用论文真实名称或简称（如 AgeMem），**禁止在正文中单独输出 `[P4]`、`P4` 这类内部编号**；\n"
        "- 凡涉及具体论文事实时，请在句末使用 `[P论文ID-p.页码]`（例如 `[P1-p.3]`）标注出处；引用个人笔记时使用 `[N笔记ID]`；\n"
        "- 用自然、专业的科研语气作答，**不要提及“检索片段”“上下文被截断”等后台系统术语**；若某细节证据未覆盖，直接说明原文未展开即可。\n\n"
        f"## 近期对话上下文\n{recent_history}\n\n"
        f"## 用户问题\n{question}\n\n"
        f"## 已检索论文与笔记证据\n{chr(10).join(evidence_blocks)[:28000]}"
    )

    chunks = []
    for piece in ai_client.call_llm_chat_stream(
        user_prompt=stream_qa_prompt,
        system_prompt=build_system_prompt(),
        temperature=0.2,
    ):
        chunks.append(piece)
        yield {"event": "delta", "data": {"text": piece}}

    answer_md = "".join(chunks).strip()
    raw_citations = _extract_stream_citations(answer_md, retrieved_chunks, ready_ids)
    verified = verify_citations_and_answer(
        answer_text=answer_md,
        raw_citations=raw_citations,
        allowed_paper_ids=ready_ids,
        insufficient_evidence_flag=False,
    )
    agent_trace = {
        "intent": plan["intent"],
        "need_retrieval": True,
        "reasoning": plan.get("reasoning") or "",
        "prompt_used": "paper_qa.md",
        "tool_calls": executed_traces,
    }
    with db_session() as conn:
        conn.execute(
            """
            INSERT INTO qa_history (
                topic_id, scope_type, paper_ids_json, question, answer,
                agent_trace_json, citations_json, verification_summary_json,
                coverage_json, mode, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                topic_id,
                scope_type,
                json.dumps(ready_ids),
                question,
                answer_md,
                json.dumps(agent_trace, ensure_ascii=False),
                json.dumps(verified["citations"], ensure_ascii=False),
                json.dumps(verified["summary"], ensure_ascii=False),
                json.dumps(coverage, ensure_ascii=False),
                "api",
                now_iso(),
            ),
        )
    yield {
        "event": "done",
        "data": {
            "question": question,
            "answer_markdown": answer_md,
            "mode": "api",
            "agent_trace": agent_trace,
            "coverage": coverage,
            "matched_notes": matched_notes,
            "citations": verified["citations"],
            "verification": verified["summary"],
        },
    }
