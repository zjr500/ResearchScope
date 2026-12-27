import hashlib
import json
import re
from pathlib import Path
from typing import Any

import pymupdf as fitz

from app.config import settings
from app.database import db_session, json_loads_safe, now_iso
from app.prompts import build_system_prompt, load_prompt_md
from app.services.ai_client import ai_client, local_fallback_embedding, parse_json_from_text
from app.services.retriever import cosine_similarity, lexical_overlap_score, retrieve_scoped_chunks
from app.services.verifier import verify_citations_and_answer

SOURCE_TYPE_LABELS: dict[str, str] = {
    "manual": "个人阅读笔记",
    "selection": "论文选区笔记",
    "qa": "AI 问答转笔记",
    "comparison": "跨论文分析成果",
}


def _strip_markdown_for_excerpt(md_text: str, max_len: int = 130) -> str:
    if not md_text:
        return ""
    cleaned = re.sub(r"!\[[^\]]*\]\([^)]+\)", "[框选截图] ", md_text)
    cleaned = re.sub(r"```[\s\S]*?```", " ", cleaned)
    cleaned = re.sub(r"^\|.*\|$", " ", cleaned, flags=re.MULTILINE)
    cleaned = re.sub(r"[#>*`~_\-]+", " ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if len(cleaned) <= max_len:
        return cleaned
    return f"{cleaned[:max_len]}…"


def _auto_note_title(
    title: str,
    source_type: str,
    content_markdown: str,
    selected_text: str,
    question: str,
    page_num: int | None,
) -> str:
    raw = (title or "").strip()
    if raw:
        return raw[:140]
    if question.strip():
        q = re.sub(r"\s+", " ", question.strip())
        return q[:64] + ("…" if len(q) > 64 else "")
    if selected_text.strip():
        s = re.sub(r"\s+", " ", selected_text.strip())
        return s[:56] + ("…" if len(s) > 56 else "")
    plain = _strip_markdown_for_excerpt(content_markdown, 56)
    if plain:
        return plain
    if source_type == "selection" and page_num:
        return f"第 {page_num} 页选区批注"
    return SOURCE_TYPE_LABELS.get(source_type, "个人研究笔记")


def _compute_note_embedding(
    title: str,
    content_markdown: str,
    selected_text: str,
    question: str,
    tags: list[str],
) -> tuple[list[float], str]:
    combined = "\n".join(
        part
        for part in [
            title.strip(),
            " ".join(tags),
            question.strip(),
            selected_text.strip(),
            content_markdown.strip(),
        ]
        if part
    )[:6000]
    if not combined:
        return local_fallback_embedding("empty"), "local-ngram-fallback"
    try:
        vecs, model_used = ai_client.embed_texts([combined])
        if vecs and vecs[0]:
            return vecs[0], model_used
    except Exception:
        pass
    return local_fallback_embedding(combined), "local-ngram-fallback"


def _resolve_crop_path_from_url(crop_image_url: str) -> str:
    if not crop_image_url:
        return ""
    prefix = "/api/crops/"
    clean_url = crop_image_url.split("?", 1)[0].strip()
    if clean_url.startswith(prefix):
        fname = Path(clean_url[len(prefix) :]).name
        candidate = settings.crop_img_dir / fname
        if candidate.exists():
            return str(candidate)
    return ""


def _serialize_note_rows(rows: list[Any], conn: Any) -> list[dict[str, Any]]:
    if not rows:
        return []

    topic_map = {
        int(t["id"]): t["name"]
        for t in conn.execute("SELECT id, name FROM topics").fetchall()
    }
    paper_map = {
        int(p["id"]): {
            "id": int(p["id"]),
            "title": p["title"],
            "year": p["year"],
            "folder_id": p["folder_id"],
        }
        for p in conn.execute("SELECT id, title, year, folder_id FROM papers").fetchall()
    }

    results: list[dict[str, Any]] = []
    for r in rows:
        pid = int(r["paper_id"]) if r["paper_id"] is not None else None
        raw_pids = json_loads_safe(r["paper_ids_json"], [])
        norm_pids: list[int] = []
        for item in raw_pids:
            try:
                val = int(item)
                if val not in norm_pids:
                    norm_pids.append(val)
            except (TypeError, ValueError):
                continue
        if pid is not None and pid not in norm_pids:
            norm_pids.insert(0, pid)

        linked_papers = [paper_map[p] for p in norm_pids if p in paper_map]
        primary_paper = paper_map.get(pid) if pid is not None else (linked_papers[0] if len(linked_papers) == 1 else None)

        tid = int(r["topic_id"]) if r["topic_id"] is not None else None
        crop_path_str = r["crop_image_path"] or ""
        crop_url = ""
        if crop_path_str:
            crop_file = Path(crop_path_str)
            if crop_file.exists():
                crop_url = f"/api/crops/{crop_file.name}"

        excerpt_src = r["content_markdown"] or r["selected_text"] or r["question"] or ""
        source_type = r["source_type"] or "manual"
        results.append(
            {
                "id": int(r["id"]),
                "topic_id": tid,
                "topic_name": topic_map.get(tid, "未分类专题") if tid is not None else "全局笔记",
                "paper_id": pid,
                "paper_title": primary_paper["title"] if primary_paper else "",
                "paper_ids": norm_pids,
                "linked_papers": linked_papers,
                "page_num": int(r["page_num"]) if r["page_num"] is not None else None,
                "source_type": source_type,
                "source_label": SOURCE_TYPE_LABELS.get(source_type, "个人阅读笔记"),
                "selection_mode": r["selection_mode"] or "",
                "title": r["title"],
                "content_markdown": r["content_markdown"] or "",
                "excerpt": _strip_markdown_for_excerpt(excerpt_src),
                "selected_text": r["selected_text"] or "",
                "question": r["question"] or "",
                "crop_image_url": crop_url,
                "bbox_1000": json_loads_safe(r["bbox_json"], []),
                "citations": json_loads_safe(r["citations_json"], []),
                "tags": json_loads_safe(r["tags_json"], []),
                "created_at": r["created_at"],
                "updated_at": r["updated_at"],
            }
        )
    return results


def create_note(
    title: str = "",
    content_markdown: str = "",
    source_type: str = "manual",
    selection_mode: str = "",
    topic_id: int | None = None,
    paper_id: int | None = None,
    paper_ids: list[int] | None = None,
    page_num: int | None = None,
    selected_text: str = "",
    question: str = "",
    crop_image_url: str = "",
    bbox_1000: list[float] | None = None,
    citations: list[dict[str, Any]] | None = None,
    tags: list[str] | None = None,
) -> dict[str, Any]:
    clean_tags = [t.strip() for t in (tags or []) if t and t.strip()]
    norm_pids: list[int] = []
    for p in paper_ids or []:
        if int(p) not in norm_pids:
            norm_pids.append(int(p))
    if paper_id is not None and int(paper_id) not in norm_pids:
        norm_pids.insert(0, int(paper_id))
    if paper_id is None and len(norm_pids) == 1 and source_type != "comparison":
        paper_id = norm_pids[0]

    with db_session() as conn:
        if paper_id is not None:
            prow = conn.execute("SELECT id, folder_id FROM papers WHERE id = ?", (paper_id,)).fetchone()
            if not prow:
                raise ValueError("关联论文不存在")
            if topic_id is None and prow["folder_id"] is not None:
                topic_id = int(prow["folder_id"])
        if topic_id is not None:
            trow = conn.execute("SELECT id FROM topics WHERE id = ?", (topic_id,)).fetchone()
            if not trow:
                raise ValueError("关联专题不存在")

        crop_path = _resolve_crop_path_from_url(crop_image_url)
        effective_md = content_markdown.strip()
        if not effective_md and source_type == "selection":
            parts = []
            if crop_image_url:
                parts.append(f"![第 {page_num or 1} 页框选内容]({crop_image_url})")
            if selected_text.strip():
                parts.append(
                    "\n".join(f"> {line}" for line in selected_text.strip().splitlines() if line.strip())
                )
            effective_md = "\n\n".join(parts)

        final_title = _auto_note_title(
            title=title,
            source_type=source_type,
            content_markdown=effective_md,
            selected_text=selected_text,
            question=question,
            page_num=page_num,
        )
        emb_vec, emb_model = _compute_note_embedding(
            title=final_title,
            content_markdown=effective_md,
            selected_text=selected_text,
            question=question,
            tags=clean_tags,
        )
        ts = now_iso()
        cur = conn.execute(
            """
            INSERT INTO notes (
                topic_id, paper_id, paper_ids_json, page_num, source_type, selection_mode,
                title, content_markdown, selected_text, question, crop_image_path,
                bbox_json, citations_json, tags_json, embedding_json, embedding_model,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                topic_id,
                paper_id,
                json.dumps(norm_pids),
                page_num,
                source_type,
                selection_mode or "",
                final_title,
                effective_md,
                selected_text.strip(),
                question.strip(),
                crop_path,
                json.dumps(bbox_1000 or []),
                json.dumps(citations or [], ensure_ascii=False),
                json.dumps(clean_tags, ensure_ascii=False),
                json.dumps(emb_vec),
                emb_model,
                ts,
                ts,
            ),
        )
        note_id = int(cur.lastrowid)
        row = conn.execute("SELECT * FROM notes WHERE id = ?", (note_id,)).fetchone()
        return _serialize_note_rows([row], conn)[0]


def get_note(note_id: int) -> dict[str, Any] | None:
    with db_session() as conn:
        row = conn.execute("SELECT * FROM notes WHERE id = ?", (note_id,)).fetchone()
        if not row:
            return None
        return _serialize_note_rows([row], conn)[0]


def update_note(
    note_id: int,
    title: str | None = None,
    content_markdown: str | None = None,
    topic_id: int | None = None,
    paper_id: int | None = None,
    page_num: int | None = None,
    tags: list[str] | None = None,
    update_page_num: bool = False,
    update_topic_id: bool = False,
    update_paper_id: bool = False,
) -> dict[str, Any]:
    with db_session() as conn:
        existing = conn.execute("SELECT * FROM notes WHERE id = ?", (note_id,)).fetchone()
        if not existing:
            raise ValueError("笔记不存在")

        next_title = title.strip() if title is not None and title.strip() else existing["title"]
        next_md = content_markdown if content_markdown is not None else existing["content_markdown"]
        next_tags = (
            [t.strip() for t in tags if t and t.strip()]
            if tags is not None
            else json_loads_safe(existing["tags_json"], [])
        )
        next_topic_id = topic_id if update_topic_id else existing["topic_id"]
        next_paper_id = paper_id if update_paper_id else existing["paper_id"]
        next_page_num = page_num if update_page_num else existing["page_num"]

        norm_pids = json_loads_safe(existing["paper_ids_json"], [])
        if update_paper_id:
            old_pid = existing["paper_id"]
            if old_pid is not None and old_pid != next_paper_id:
                norm_pids = [pid for pid in norm_pids if int(pid) != int(old_pid)]
        if next_paper_id is not None and int(next_paper_id) not in norm_pids:
            norm_pids.insert(0, int(next_paper_id))

        emb_vec, emb_model = _compute_note_embedding(
            title=next_title,
            content_markdown=next_md,
            selected_text=existing["selected_text"] or "",
            question=existing["question"] or "",
            tags=next_tags,
        )
        conn.execute(
            """
            UPDATE notes
            SET title = ?,
                content_markdown = ?,
                topic_id = ?,
                paper_id = ?,
                paper_ids_json = ?,
                page_num = ?,
                tags_json = ?,
                embedding_json = ?,
                embedding_model = ?,
                updated_at = ?
            WHERE id = ?
            """,
            (
                next_title,
                next_md,
                next_topic_id,
                next_paper_id,
                json.dumps(norm_pids),
                next_page_num,
                json.dumps(next_tags, ensure_ascii=False),
                json.dumps(emb_vec),
                emb_model,
                now_iso(),
                note_id,
            ),
        )
        updated = conn.execute("SELECT * FROM notes WHERE id = ?", (note_id,)).fetchone()
        return _serialize_note_rows([updated], conn)[0]


def delete_note(note_id: int) -> bool:
    with db_session() as conn:
        cur = conn.execute("DELETE FROM notes WHERE id = ?", (note_id,))
        return cur.rowcount > 0


def list_notes(
    topic_id: int | None = None,
    paper_id: int | None = None,
    source_type: str | None = None,
    keyword: str | None = None,
) -> list[dict[str, Any]]:
    sql = "SELECT * FROM notes WHERE 1 = 1"
    params: list[Any] = []
    if topic_id is not None:
        sql += " AND topic_id = ?"
        params.append(topic_id)
    if source_type and source_type.strip():
        sql += " AND source_type = ?"
        params.append(source_type.strip())
    sql += " ORDER BY updated_at DESC, id DESC"

    with db_session() as conn:
        rows = conn.execute(sql, params).fetchall()
        items = _serialize_note_rows(rows, conn)

    if paper_id is not None:
        target_pid = int(paper_id)
        items = [
            n for n in items if n["paper_id"] == target_pid or target_pid in n["paper_ids"]
        ]

    if keyword and keyword.strip():
        kw = keyword.strip().lower()
        items = [
            n
            for n in items
            if kw in n["title"].lower()
            or kw in n["content_markdown"].lower()
            or kw in n["selected_text"].lower()
            or kw in n["question"].lower()
            or kw in n["paper_title"].lower()
            or kw in n["topic_name"].lower()
            or any(kw in t.lower() for t in n["tags"])
        ]
    return items


def retrieve_relevant_notes(
    query: str,
    topic_id: int | None = None,
    paper_ids: list[int] | None = None,
    note_ids: list[int] | None = None,
    top_k: int = 6,
) -> list[dict[str, Any]]:
    sql = "SELECT * FROM notes WHERE 1 = 1"
    params: list[Any] = []
    if note_ids:
        placeholders = ",".join("?" for _ in note_ids)
        sql += f" AND id IN ({placeholders})"
        params.extend(note_ids)
    elif topic_id is not None:
        sql += " AND topic_id = ?"
        params.append(topic_id)

    with db_session() as conn:
        rows = conn.execute(sql, params).fetchall()
        if not rows:
            return []
        serialized = _serialize_note_rows(rows, conn)
        emb_by_id = {
            int(r["id"]): json_loads_safe(r["embedding_json"], [])
            for r in rows
        }

    if paper_ids:
        allowed_pids = {int(p) for p in paper_ids}
        serialized = [
            n
            for n in serialized
            if (n["paper_id"] in allowed_pids)
            or any(pid in allowed_pids for pid in n["paper_ids"])
        ]
        if not serialized:
            return []

    query_vec_api: list[float] = []
    try:
        vecs, _ = ai_client.embed_texts([query])
        if vecs:
            query_vec_api = vecs[0]
    except Exception:
        query_vec_api = []
    query_vec_local = local_fallback_embedding(query)

    scored: list[dict[str, Any]] = []
    for note in serialized:
        full_text = "\n".join(
            part
            for part in [
                note["title"],
                " ".join(note["tags"]),
                note["question"],
                note["selected_text"],
                note["content_markdown"],
            ]
            if part
        )
        n_vec = emb_by_id.get(note["id"], [])
        if query_vec_api and len(n_vec) == len(query_vec_api):
            sem = cosine_similarity(query_vec_api, n_vec)
        else:
            local_vec = n_vec if len(n_vec) == len(query_vec_local) else local_fallback_embedding(full_text)
            sem = cosine_similarity(query_vec_local, local_vec)
        lex = lexical_overlap_score(query, full_text)
        score = round(0.70 * sem + 0.30 * lex, 4)
        scored.append({**note, "score": score})

    scored.sort(key=lambda x: (x["score"], x["updated_at"]), reverse=True)
    return scored[:top_k]


def answer_notes_question(
    question: str,
    topic_id: int | None = None,
    note_ids: list[int] | None = None,
    include_paper_evidence: bool = True,
    top_k: int = 6,
) -> dict[str, Any]:
    """基于个人笔记（及可选关联论文原文）执行 RAG 问答，返回笔记引用与论文页码溯源。"""
    matched_notes = retrieve_relevant_notes(
        query=question,
        topic_id=topic_id,
        note_ids=note_ids,
        top_k=top_k,
    )
    if not matched_notes:
        return {
            "question": question,
            "answer_markdown": "当前检索范围内尚无个人笔记。请先在阅读器中划选保存笔记、将 AI 回答或跨论文对比保存为笔记，或手动新建笔记后再提问。",
            "mode": "empty_notes",
            "matched_notes": [],
            "citations": [],
            "verification": {
                "overall_level": "insufficient_evidence",
                "message": "选定范围内暂无个人笔记可供检索。",
                "total_citations": 0,
                "verified_count": 0,
                "weak_count": 0,
                "out_of_scope_count": 0,
                "invalid_count": 0,
                "insufficient_evidence": True,
            },
        }

    # 汇总关联的已解析论文 ID，补充检索对应论文原文块以便交叉印证
    linked_pids: list[int] = []
    for n in matched_notes:
        for pid in n["paper_ids"]:
            if pid not in linked_pids:
                linked_pids.append(pid)

    if include_paper_evidence and topic_id is not None:
        with db_session() as conn:
            t_pids = conn.execute(
                """
                SELECT p.id FROM topic_papers tp
                JOIN papers p ON p.id = tp.paper_id
                WHERE tp.topic_id = ? AND p.parse_status IN ('completed', 'partial')
                """,
                (topic_id,),
            ).fetchall()
            for r in t_pids:
                if int(r["id"]) not in linked_pids:
                    linked_pids.append(int(r["id"]))

    paper_chunks: list[dict[str, Any]] = []
    if include_paper_evidence and linked_pids:
        paper_chunks = retrieve_scoped_chunks(
            query=question,
            paper_ids=linked_pids,
            top_k=min(6, max(3, len(linked_pids) * 2)),
            ensure_multi_paper_diversity=True,
        )

    mode = "api" if ai_client.is_configured else "fallback_no_key"
    raw_citations: list[dict[str, Any]] = []
    insufficient_flag = False

    if ai_client.is_configured:
        notes_ctx = "\n\n".join(
            f"=== [个人笔记 N{n['id']}] 标题：{n['title']} | 来源：{n['source_label']} | 专题：{n['topic_name']}"
            + (f" | 关联论文 P{n['paper_id']}" + (f"-p.{n['page_num']}" if n["page_num"] else "") if n["paper_id"] else "")
            + f" ===\n"
            + (f"选区原文：{n['selected_text']}\n" if n["selected_text"] else "")
            + f"笔记正文：\n{n['content_markdown'][:2200]}"
            for n in matched_notes
        )
        papers_ctx = (
            "\n\n".join(
                f"=== [关联论文原文 P{c['paper_id']}-p.{c['page_num']}] 《{c['paper_title']}》 ({c['section']}) ===\n{c['content']}"
                for c in paper_chunks
            )
            if paper_chunks
            else "（未启用或暂无关联论文原文片段）"
        )
        user_prompt = (
            "请结合下方检索到的【用户个人笔记】与【关联论文原文证据】回答问题。\n"
            "要求：\n"
            "1. 优先整合用户在个人笔记中记录的观点、批注、问题与对比结论，引用笔记时使用 `[N笔记ID]`（如 `[N1]`）；\n"
            "2. 引用论文原文事实或实验数据时，使用 `[P论文ID-p.页码]`（如 `[P1-p.2]`），并在 `citations` 数组中提供原文摘录 `quote`；\n"
            "3. 明确区分「个人笔记中的思考/假设」与「论文原文报告的事实」，若证据不足以回答则说明边界并置 `insufficient_evidence` 为 `true`。\n\n"
            f"## 用户问题\n{question}\n\n"
            f"## 检索到的个人笔记\n{notes_ctx}\n\n"
            f"## 关联论文原文证据\n{papers_ctx}\n\n"
            "请输出如下 JSON 格式：\n"
            '{\n  "insufficient_evidence": false,\n  "answer_markdown": "带 [N笔记ID] 与 [P论文ID-p.页码] 标注的回答",\n'
            '  "citations": [{"paper_id": 1, "page": 2, "section": "", "claim": "支撑论断", "quote": "原文摘录"}]\n}'
        )
        llm_raw = ai_client.call_llm_chat(
            user_prompt=user_prompt,
            system_prompt=build_system_prompt("个人笔记与文献联合 RAG 助手"),
        )
        parsed = parse_json_from_text(llm_raw, default=None)
        if isinstance(parsed, dict) and parsed.get("answer_markdown"):
            insufficient_flag = bool(parsed.get("insufficient_evidence", False))
            answer_md = str(parsed["answer_markdown"])
            raw_citations = parsed.get("citations") or []
        else:
            answer_md = llm_raw
    else:
        lines = [
            f"围绕问题 **「{question}」**，从个人笔记库中检索到 **{len(matched_notes)}** 条相关记录：\n",
        ]
        for n in matched_notes[:4]:
            loc = ""
            if n["paper_id"] and n["page_num"]:
                loc = f" · 关联 `[P{n['paper_id']}-p.{n['page_num']}]`"
                if n["selected_text"]:
                    raw_citations.append(
                        {
                            "paper_id": n["paper_id"],
                            "page": n["page_num"],
                            "section": n["source_label"],
                            "claim": f"笔记《{n['title']}》关联的原文选区",
                            "quote": n["selected_text"][:180],
                        }
                    )
            lines.append(
                f"- **《{n['title']}》**（{n['source_label']} · {n['topic_name']}）：{n['excerpt']} `[N{n['id']}]`{loc}"
            )
        if paper_chunks:
            lines.append("\n### 关联论文原文印证")
            for c in paper_chunks[:3]:
                snippet = c["content"][:180].replace("\n", " ")
                lines.append(
                    f"- **《{c['paper_title']}》**（`{c['section']}`）：{snippet} `[P{c['paper_id']}-p.{c['page_num']}]`"
                )
                raw_citations.append(
                    {
                        "paper_id": c["paper_id"],
                        "page": c["page_num"],
                        "section": c["section"],
                        "claim": f"来自《{c['paper_title']}》第 {c['page_num']} 页的印证片段",
                        "quote": c["content"][:180],
                    }
                )
        answer_md = "\n".join(lines)

    verified = (
        verify_citations_and_answer(
            answer_text=answer_md,
            raw_citations=raw_citations,
            allowed_paper_ids=linked_pids,
            insufficient_evidence_flag=insufficient_flag,
        )
        if linked_pids
        else {
            "citations": [],
            "summary": {
                "overall_level": "notes_only",
                "message": f"本次回答基于 {len(matched_notes)} 条个人笔记生成（未关联具体论文页面）。",
                "total_citations": 0,
                "verified_count": 0,
                "weak_count": 0,
                "out_of_scope_count": 0,
                "invalid_count": 0,
                "insufficient_evidence": insufficient_flag,
            },
        }
    )

    with db_session() as conn:
        conn.execute(
            """
            INSERT INTO qa_history (
                topic_id, scope_type, paper_ids_json, question, answer,
                agent_trace_json, citations_json, verification_summary_json,
                coverage_json, mode, created_at
            ) VALUES (?, 'notes', ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                topic_id,
                json.dumps(linked_pids),
                question,
                answer_md,
                json.dumps(
                    {
                        "intent": "notes_qa",
                        "note_ids": [n["id"] for n in matched_notes],
                    },
                    ensure_ascii=False,
                ),
                json.dumps(verified["citations"], ensure_ascii=False),
                json.dumps(verified["summary"], ensure_ascii=False),
                json.dumps(
                    {"matched_note_count": len(matched_notes), "covered_count": len(linked_pids), "requested_count": len(linked_pids)},
                    ensure_ascii=False,
                ),
                mode,
                now_iso(),
            ),
        )

    return {
        "question": question,
        "answer_markdown": answer_md,
        "mode": mode,
        "matched_notes": matched_notes,
        "citations": verified["citations"],
        "verification": verified["summary"],
    }


def crop_paper_region(
    paper_id: int,
    page_num: int,
    bbox_1000: list[float],
) -> dict[str, Any]:
    """根据前端在 PDF 页面上框选的归一化坐标 [ymin, xmin, ymax, xmax] (0~1000) 裁剪高清 PNG 并提取区域文本。"""
    if len(bbox_1000) != 4:
        raise ValueError("裁剪框坐标格式应为 [ymin, xmin, ymax, xmax]")

    ymin, xmin, ymax, xmax = [max(0.0, min(1000.0, float(v))) for v in bbox_1000]
    if ymax < ymin:
        ymin, ymax = ymax, ymin
    if xmax < xmin:
        xmin, xmax = xmax, xmin
    if (ymax - ymin) < 8 or (xmax - xmin) < 8:
        raise ValueError("框选区域过小，请拖动框选完整的公式、图表或段落区域")

    with db_session() as conn:
        paper = conn.execute(
            "SELECT id, title, pdf_path, page_count FROM papers WHERE id = ?",
            (paper_id,),
        ).fetchone()
        if not paper:
            raise ValueError("论文不存在")
        if page_num < 1 or page_num > int(paper["page_count"]):
            raise ValueError(f"页码超出范围 (1~{paper['page_count']})")

        page_row = conn.execute(
            "SELECT formulas_json, figures_tables_json, vlm_markdown FROM paper_pages WHERE paper_id = ? AND page_num = ?",
            (paper_id, page_num),
        ).fetchone()

    pdf_path = Path(paper["pdf_path"])
    if not pdf_path.exists():
        raise ValueError("原始 PDF 文件不存在")

    norm_bbox = [round(ymin, 1), round(xmin, 1), round(ymax, 1), round(xmax, 1)]
    digest = hashlib.md5(f"{paper_id}:{page_num}:{norm_bbox}".encode("utf-8")).hexdigest()[:10]
    file_name = f"paper_{paper_id}_p{page_num}_{digest}.png"
    out_path = settings.crop_img_dir / file_name

    doc = fitz.open(str(pdf_path))
    try:
        page = doc[page_num - 1]
        pw, ph = page.rect.width, page.rect.height
        clip_rect = fitz.Rect(
            (xmin / 1000.0) * pw,
            (ymin / 1000.0) * ph,
            (xmax / 1000.0) * pw,
            (ymax / 1000.0) * ph,
        )
        zoom = settings.main_figure_dpi / 72.0
        pix = page.get_pixmap(matrix=fitz.Matrix(zoom, zoom), clip=clip_rect, alpha=False)
        pix.save(str(out_path))

        pad_rect = fitz.Rect(
            max(0.0, clip_rect.x0 - 4),
            max(0.0, clip_rect.y0 - 4),
            min(pw, clip_rect.x1 + 4),
            min(ph, clip_rect.y1 + 4),
        )
        extracted_text = (page.get_textbox(pad_rect) or "").strip()
        if not extracted_text:
            words = page.get_text("words", clip=pad_rect) or []
            extracted_text = " ".join(str(w[4]) for w in words if len(w) > 4).strip()
    finally:
        doc.close()

    formulas = json_loads_safe(page_row["formulas_json"], []) if page_row else []
    figures_tables = json_loads_safe(page_row["figures_tables_json"], []) if page_row else []

    return {
        "paper_id": paper_id,
        "paper_title": paper["title"],
        "page_num": page_num,
        "bbox_1000": norm_bbox,
        "file_name": file_name,
        "image_path": str(out_path),
        "image_url": f"/api/crops/{file_name}",
        "extracted_text": extracted_text,
        "page_formulas": formulas,
        "page_figures_tables": figures_tables,
    }


def analyze_cropped_region(
    paper_id: int,
    page_num: int,
    bbox_1000: list[float],
    action: str = "explain",
) -> dict[str, Any]:
    """针对矩形框选裁剪出的公式、架构图或实验表格执行多模态翻译或深度讲解。"""
    crop = crop_paper_region(paper_id=paper_id, page_num=page_num, bbox_1000=bbox_1000)
    image_path = crop["image_path"]
    extracted_text = crop["extracted_text"]
    paper_title = crop["paper_title"]

    with db_session() as conn:
        page_row = conn.execute(
            "SELECT vlm_markdown, raw_pdf_text FROM paper_pages WHERE paper_id = ? AND page_num = ?",
            (paper_id, page_num),
        ).fetchone()
    page_context = ((page_row["vlm_markdown"] or page_row["raw_pdf_text"]) if page_row else "")[:2600]

    if action == "translate":
        if ai_client.is_configured:
            vlm_prompt = (
                f"所属论文：《{paper_title}》第 {page_num} 页。\n"
                f"底层提取文本参考：{extracted_text or '（框选区域为图形/公式，无直接内嵌文本）'}\n\n"
                "请识别这张论文框选截图中的英文/数学公式/图表文字，将其精准翻译为符合学术规范的中文，"
                "保留专业缩写与数学符号不变，并输出 JSON：\n"
                '{"translation": "学术译文（若有公式请用 LaTeX 写出并附中文含义）", '
                '"key_terms": [{"term": "术语或符号", "explanation": "释义"}], '
                '"sentence_notes": "图表或公式理解要点"}'
            )
            raw = ai_client.call_vlm_with_image(
                prompt=vlm_prompt,
                image_path_or_url=image_path,
                system_prompt=build_system_prompt(),
            )
            parsed = parse_json_from_text(raw, default=None)
            if isinstance(parsed, dict) and parsed.get("translation"):
                return {
                    "mode": "api",
                    "crop": crop,
                    "translation": str(parsed.get("translation") or ""),
                    "key_terms": parsed.get("key_terms") or [],
                    "sentence_notes": str(parsed.get("sentence_notes") or ""),
                }
            return {
                "mode": "api",
                "crop": crop,
                "translation": raw,
                "key_terms": [],
                "sentence_notes": "",
            }

        fallback_src = extracted_text or "（该框选区域为纯图形/公式区域，未提取到内嵌文字）"
        return {
            "mode": "fallback_no_key",
            "crop": crop,
            "translation": f"【未填个人 API Key · 框选区域演示】已裁剪第 {page_num} 页区域。配置 API Key 后将调用视觉大模型直接识别并翻译框选截图中的公式、图表或段落：\n{fallback_src}",
            "key_terms": [],
            "sentence_notes": "可在右上角「API 设置」中填入个人密钥启用多模态框选翻译。",
        }

    # action == "explain"
    if ai_client.is_configured:
        explain_prompt = (
            f"用户在阅读论文《{paper_title}》（论文 ID: P{paper_id}）第 {page_num} 页时，框选了上方截图中的区域（可能是数学公式、模型架构图或实验表格）。\n"
            f"框选区域内嵌文本：{extracted_text or '（以视觉图像为准）'}\n"
            f"本页上下文参考：\n{page_context}\n\n"
            "请结合本页上下文深入讲解该框选区域的内容：\n"
            "- 若为数学公式：写出完整公式，逐个解释符号含义与推导直觉；\n"
            "- 若为模型架构图：按输入→核心模块→输出梳理数据流与设计意图；\n"
            "- 若为实验表格/曲线：归纳对比基线、关键指标提升与实验结论。\n"
            f"关键事实请标注 `[P{paper_id}-p.{page_num}]`，并输出 JSON：\n"
            '{"answer_markdown": "结构化讲解正文", "citations": [{"paper_id": '
            + str(paper_id)
            + ', "page": '
            + str(page_num)
            + ', "section": "框选区域", "claim": "核心结论", "quote": "本页对应原文原句"}]}'
        )
        raw = ai_client.call_vlm_with_image(
            prompt=explain_prompt,
            image_path_or_url=image_path,
            system_prompt=build_system_prompt(),
        )
        parsed = parse_json_from_text(raw, default=None)
        if isinstance(parsed, dict) and parsed.get("answer_markdown"):
            answer_md = str(parsed["answer_markdown"])
            raw_citations = parsed.get("citations") or []
        else:
            answer_md = f"{raw}\n\n`[P{paper_id}-p.{page_num}]`"
            raw_citations = []
    else:
        matched_elements: list[str] = []
        for fm in crop["page_formulas"][:3]:
            matched_elements.append(f"- 公式：`{fm.get('latex') or fm.get('raw_text', '')}` — {fm.get('meaning', '')}")
        for ft in crop["page_figures_tables"][:3]:
            matched_elements.append(
                f"- 图表 **{ft.get('label', ft.get('kind', '图表'))}**：{ft.get('caption', '')} {ft.get('summary', '')}"
            )
        elem_block = "\n".join(matched_elements) if matched_elements else "- 本页未检出预提取的独立公式或题注条目。"
        quote_seed = (extracted_text or page_context)[:180]
        answer_md = (
            f"### 第 {page_num} 页框选区域解析 `[P{paper_id}-p.{page_num}]`\n\n"
            f"- **框选区域提取文本**：{extracted_text or '（图形区域，建议在右上角配置个人 API Key 启用视觉模型逐像素解读）'}\n"
            f"### 本页关联图表与公式上下文\n{elem_block}"
        )
        raw_citations = (
            [
                {
                    "paper_id": paper_id,
                    "page": page_num,
                    "section": "框选区域所在页",
                    "claim": f"来自《{paper_title}》第 {page_num} 页框选上下文",
                    "quote": quote_seed,
                }
            ]
            if quote_seed
            else []
        )

    verified = verify_citations_and_answer(
        answer_text=answer_md,
        raw_citations=raw_citations,
        allowed_paper_ids=[paper_id],
        insufficient_evidence_flag=False,
    )
    return {
        "question": f"讲解第 {page_num} 页框选区域",
        "crop": crop,
        "answer_markdown": answer_md,
        "mode": "api" if ai_client.is_configured else "fallback_no_key",
        "coverage": {
            "scope_type": "single",
            "topic_id": None,
            "requested_count": 1,
            "covered_count": 1,
            "ready_papers": [{"id": paper_id, "title": paper_title}],
            "skipped_papers": [],
            "ready_paper_ids": [paper_id],
        },
        "citations": verified["citations"],
        "verification": verified["summary"],
    }


def list_paper_highlights(paper_id: int) -> list[dict[str, Any]]:
    with db_session() as conn:
        rows = conn.execute(
            """
            SELECT id, paper_id, page_num, selection_mode, selected_text, rects_json, color, note_id, created_at
            FROM paper_highlights
            WHERE paper_id = ?
            ORDER BY page_num ASC, id ASC
            """,
            (paper_id,),
        ).fetchall()
    return [
        {
            "id": int(r["id"]),
            "paper_id": int(r["paper_id"]),
            "page_num": int(r["page_num"]),
            "selection_mode": r["selection_mode"],
            "selected_text": r["selected_text"],
            "rects": json_loads_safe(r["rects_json"], []),
            "color": r["color"],
            "note_id": r["note_id"],
            "created_at": r["created_at"],
        }
        for r in rows
    ]


def create_paper_highlight(
    paper_id: int,
    page_num: int,
    selection_mode: str = "text",
    selected_text: str = "",
    rects: list[list[float]] | None = None,
    color: str = "amber",
    note_id: int | None = None,
) -> dict[str, Any]:
    norm_rects: list[list[float]] = []
    for r in rects or []:
        if isinstance(r, (list, tuple)) and len(r) == 4:
            norm_rects.append([round(max(0.0, min(1.0, float(v))), 5) for v in r])
    if not norm_rects:
        raise ValueError("缺少有效的高亮坐标区域")

    with db_session() as conn:
        paper = conn.execute("SELECT id, page_count FROM papers WHERE id = ?", (paper_id,)).fetchone()
        if not paper:
            raise ValueError("论文不存在")
        if page_num < 1 or page_num > int(paper["page_count"]):
            raise ValueError(f"页码超出范围 (1~{paper['page_count']})")

        ts = now_iso()
        cur = conn.execute(
            """
            INSERT INTO paper_highlights (
                paper_id, page_num, selection_mode, selected_text, rects_json, color, note_id, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                paper_id,
                page_num,
                selection_mode,
                selected_text.strip(),
                json.dumps(norm_rects),
                color or "amber",
                note_id,
                ts,
            ),
        )
        hid = int(cur.lastrowid)
    return {
        "id": hid,
        "paper_id": paper_id,
        "page_num": page_num,
        "selection_mode": selection_mode,
        "selected_text": selected_text.strip(),
        "rects": norm_rects,
        "color": color or "amber",
        "note_id": note_id,
        "created_at": ts,
    }


def delete_paper_highlight(highlight_id: int) -> bool:
    with db_session() as conn:
        cur = conn.execute("DELETE FROM paper_highlights WHERE id = ?", (highlight_id,))
        return cur.rowcount > 0
