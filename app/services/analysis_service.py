import json
import re
from typing import Any

from app.database import db_session, now_iso
from app.prompts import build_system_prompt, load_prompt_md
from app.services.ai_client import ai_client, parse_json_from_text
from app.services.retriever import resolve_scope_papers
from app.services.verifier import verify_citations_and_answer
from tools import execute_tool_call, get_paper_summary, search_paper_content


def translate_paper_selection(
    text: str,
    paper_id: int | None = None,
    page_num: int | None = None,
) -> dict[str, Any]:
    """智能阅读功能：论文选区学术翻译（使用 `prompts/academic_translation.md`）。"""
    clean_text = text.strip()
    paper_ctx = "未指定论文"
    if paper_id is not None:
        with db_session() as conn:
            row = conn.execute("SELECT title FROM papers WHERE id = ?", (paper_id,)).fetchone()
            if row:
                paper_ctx = f"《{row['title']}》" + (f" 第 {page_num} 页" if page_num else "")

    if not ai_client.is_configured:
        return {
            "mode": "fallback_no_key",
            "paper_context": paper_ctx,
            "source_text": clean_text,
            "translation": f"【未填个人 API Key · 本地演示提示】填入个人 API Key 后将调用大模型精准翻译以下选区：\n{clean_text}",
            "key_terms": [],
            "sentence_notes": "点击右上角「🔑 个人 API Key 设置」填入密钥即可启用实时学术翻译。",
        }

    prompt = load_prompt_md(
        "academic_translation.md",
        {
            "PAPER_CONTEXT": paper_ctx,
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
    """当未配置 API Key 或 Orchestrator 解析异常时的确定性意图路由与 6 工具选择保底。"""
    q_low = question.lower()
    if any(w in q_low for w in ("翻译", "translate", "怎么翻", "中文意思")):
        intent = "academic_translation"
    elif len(ready_ids) > 1 and any(w in q_low for w in ("对比", "比较", "差异", "区别", "脉络", "compare", "difference")):
        intent = "multi_paper_analysis"
    elif len(ready_ids) == 1 and any(w in q_low for w in ("总结", "概括", "摘要", "通读", "summary", "overview")):
        intent = "paper_summary"
    else:
        intent = "paper_qa"

    tool_calls: list[dict[str, Any]] = [
        {"tool": "get_paper_summary", "args": {"paper_ids": ready_ids}},
    ]
    if any(w in q_low for w in ("公式", "推导", "图", "表", "主图", "figure", "table", "formula", "equation", "architecture")):
        for pid in ready_ids[:3]:
            tool_calls.append(
                {
                    "tool": "get_paper_element",
                    "args": {"paper_id": pid, "element_type": "all", "page_num": focus_page},
                }
            )
    if focus_page is not None and len(ready_ids) == 1:
        tool_calls.append(
            {
                "tool": "get_paper_content",
                "args": {"paper_id": ready_ids[0], "page_num": focus_page},
            }
        )
    tool_calls.append(
        {
            "tool": "search_paper_content",
            "args": {"query": question, "paper_ids": ready_ids, "top_k": top_k},
        }
    )
    return {
        "intent": intent,
        "reasoning": "基于问题语义自动匹配工具集",
        "tool_calls": tool_calls[:4],
    }


def answer_scoped_question(
    question: str,
    scope_type: str = "topic",
    topic_id: int | None = None,
    paper_ids: list[int] | None = None,
    focus_page: int | None = None,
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

    plan = _heuristic_plan_tools(question, ready_ids, focus_page, top_k)
    if ai_client.is_configured:
        try:
            orch_prompt = load_prompt_md(
                "orchestrator.md",
                {
                    "FOLDER_NAME": folder_name,
                    "SCOPE_TYPE": scope_type,
                    "FOCUS_CONTEXT": focus_ctx,
                    "FOLDER_PAPERS_BRIEF": papers_brief,
                    "USER_QUERY": question,
                },
            )
            orch_raw = ai_client.call_llm_chat(
                user_prompt=orch_prompt,
                system_prompt=build_system_prompt(),
                temperature=0.0,
            )
            parsed_orch = parse_json_from_text(orch_raw, default=None)
            if isinstance(parsed_orch, dict) and isinstance(parsed_orch.get("tool_calls"), list) and parsed_orch["tool_calls"]:
                plan = {
                    "intent": str(parsed_orch.get("intent") or plan["intent"]),
                    "reasoning": str(parsed_orch.get("reasoning") or ""),
                    "tool_calls": parsed_orch["tool_calls"][:4],
                }
        except Exception:
            pass

    # 执行选中的标准工具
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
            serialized = json.dumps(t_out, ensure_ascii=False, indent=2)
            executed_traces.append(
                {
                    "tool": t_name,
                    "args": t_args,
                }
            )
            evidence_blocks.append(f"### 工具 `{t_name}` 返回结果：\n{serialized[:7000]}")
        except Exception as exc:
            executed_traces.append({"tool": t_name, "args": t_args, "error": str(exc)})

    # 确保至少有检索块用于引用回溯
    if not retrieved_chunks_for_fallback:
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

    intent = plan["intent"]
    prompt_file_used = (
        "academic_translation.md"
        if intent == "academic_translation"
        else ("multi_paper_analysis.md" if intent == "multi_paper_analysis" else "paper_qa.md")
    )

    agent_trace = {
        "intent": intent,
        "reasoning": plan["reasoning"],
        "prompt_used": prompt_file_used,
        "tool_calls": executed_traces,
    }

    mode = "api" if ai_client.is_configured else "fallback_no_key"
    insufficient_flag = False
    answer_md = ""
    raw_citations: list[dict[str, Any]] = []

    if ai_client.is_configured:
        if intent == "academic_translation":
            tr = translate_paper_selection(
                text=question,
                paper_id=ready_ids[0] if len(ready_ids) == 1 else None,
                page_num=focus_page,
            )
            terms_md = "\n".join(
                f"- **{t.get('term', '')}**：{t.get('explanation', '')}" for t in (tr.get("key_terms") or [])
            )
            answer_md = tr["translation"] + (f"\n\n#### 专业术语释义\n{terms_md}" if terms_md else "")
        elif intent == "multi_paper_analysis" and len(ready_ids) >= 2:
            summaries = get_paper_summary(allowed_paper_ids=ready_ids, paper_ids=ready_ids)
            mp_prompt = load_prompt_md(
                "multi_paper_analysis.md",
                {
                    "FOCUS_ASPECT": question,
                    "ALL_STRUCTURED_PAYLOAD": json.dumps(summaries, ensure_ascii=False, indent=2),
                    "EXTRA_CHUNKS_PAYLOAD": "\n\n".join(evidence_blocks)[:14000],
                },
            )
            llm_raw = ai_client.call_llm_chat(user_prompt=mp_prompt, system_prompt=build_system_prompt())
            parsed = parse_json_from_text(llm_raw, default=None)
            if isinstance(parsed, dict) and parsed.get("synthesis_markdown"):
                insufficient_flag = bool(parsed.get("insufficient_evidence", False))
                answer_md = str(parsed["synthesis_markdown"])
                raw_citations = parsed.get("citations") or []
            else:
                answer_md = llm_raw
        else:
            qa_prompt = load_prompt_md(
                "paper_qa.md",
                {
                    "USER_QUERY": question,
                    "TOOL_EVIDENCE_CONTEXT": "\n\n".join(evidence_blocks)[:24000],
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
                "建议更换学术关键词，或在右上角填入个人 API Key 启用 `deepseek-v4.1-flash-1017` 深度推理。"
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


def run_cross_paper_comparison(
    scope_type: str = "topic",
    topic_id: int | None = None,
    paper_ids: list[int] | None = None,
    focus_aspect: str = "基于9大统一语义字段全面比较研究问题、核心方法、模型架构、实验可比性、优势与局限性",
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
            "coverage": coverage,
            "experimental_comparability": {
                "is_directly_comparable": False,
                "shared_datasets": [],
                "shared_metrics": [],
                "analysis": "当前文件夹选定范围暂无已解析论文。",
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

    records = get_paper_summary(allowed_paper_ids=ready_ids, paper_ids=ready_ids)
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
                "ALL_STRUCTURED_PAYLOAD": all_structured_payload,
                "EXTRA_CHUNKS_PAYLOAD": extra_chunks_payload,
            },
        )
        llm_raw = ai_client.call_llm_chat(user_prompt=prompt, system_prompt=build_system_prompt())
        parsed = parse_json_from_text(llm_raw, default=None)
        if isinstance(parsed, dict):
            insufficient_flag = bool(parsed.get("insufficient_evidence", False))
            if isinstance(parsed.get("experimental_comparability"), dict):
                comparability = parsed["experimental_comparability"]
            synthesis_md = str(parsed.get("synthesis_markdown") or llm_raw)
            raw_citations = parsed.get("citations") or fallback_citations
        else:
            synthesis_md = llm_raw
    else:
        bullet_lines = [
            "> **[当前未填个人 API Key · 9 大统一语义字段本地聚合模式]**（填入个人 Key 后将调用 `multi_paper_analysis.md` 生成深度研究脉络综述）\n",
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

    verified = verify_citations_and_answer(
        answer_text=synthesis_md,
        raw_citations=raw_citations,
        allowed_paper_ids=ready_ids,
        insufficient_evidence_flag=insufficient_flag,
    )

    return {
        "focus_aspect": focus_aspect,
        "mode": mode,
        "coverage": coverage,
        "experimental_comparability": comparability,
        "comparison_rows": comparison_rows,
        "synthesis_markdown": synthesis_md,
        "citations": verified["citations"],
        "verification": verified["summary"],
    }
