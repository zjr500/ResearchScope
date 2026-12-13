import math
import re
from typing import Any

from app.database import db_session, json_loads_safe
from app.services.ai_client import ai_client, local_fallback_embedding


def cosine_similarity(vec_a: list[float], vec_b: list[float]) -> float:
    if not vec_a or not vec_b or len(vec_a) != len(vec_b):
        return 0.0
    dot = sum(a * b for a, b in zip(vec_a, vec_b))
    norm_a = math.sqrt(sum(a * a for a in vec_a))
    norm_b = math.sqrt(sum(b * b for b in vec_b))
    if norm_a < 1e-9 or norm_b < 1e-9:
        return 0.0
    return dot / (norm_a * norm_b)


def lexical_overlap_score(query: str, content: str) -> float:
    q_tokens = set(re.findall(r"[a-z0-9_]{2,}|[\u4e00-\u9fff]{2,}", query.lower()))
    if not q_tokens:
        q_tokens = set(re.findall(r"[\u4e00-\u9fff]|[a-z0-9]+", query.lower()))
    if not q_tokens:
        return 0.0
    c_lower = content.lower()
    hits = sum(1 for tok in q_tokens if tok in c_lower)
    return hits / len(q_tokens)


def resolve_scope_papers(
    scope_type: str,
    topic_id: int | None,
    paper_ids: list[int],
) -> dict[str, Any]:
    """
    根据单篇(single) / 指定多篇(selected) / 整个专题(topic) 解析目标论文集合，
    并明确区分已成功解析的论文与未完成/解析失败的论文（实现跨论文覆盖率检查）。
    """
    with db_session() as conn:
        if scope_type == "topic":
            if topic_id is None:
                raise ValueError("选择「整个专题」范围时必须指定 topic_id。")
            rows = conn.execute(
                """
                SELECT p.id, p.title, p.authors, p.year, p.parse_status, p.parse_error
                FROM topic_papers tp
                JOIN papers p ON p.id = tp.paper_id
                WHERE tp.topic_id = ?
                ORDER BY p.id ASC
                """,
                (topic_id,),
            ).fetchall()
        else:
            if not paper_ids:
                raise ValueError("请至少选择一篇论文进行分析。")
            placeholders = ",".join("?" for _ in paper_ids)
            if topic_id is not None:
                rows = conn.execute(
                    f"""
                    SELECT p.id, p.title, p.authors, p.year, p.parse_status, p.parse_error
                    FROM papers p
                    JOIN topic_papers tp ON tp.paper_id = p.id
                    WHERE tp.topic_id = ? AND p.id IN ({placeholders})
                    ORDER BY p.id ASC
                    """,
                    [topic_id, *paper_ids],
                ).fetchall()
            else:
                rows = conn.execute(
                    f"""
                    SELECT p.id, p.title, p.authors, p.year, p.parse_status, p.parse_error
                    FROM papers p
                    WHERE p.id IN ({placeholders})
                    ORDER BY p.id ASC
                    """,
                    paper_ids,
                ).fetchall()

    ready_papers = []
    skipped_papers = []
    for r in rows:
        info = {
            "id": int(r["id"]),
            "title": r["title"],
            "authors": r["authors"],
            "year": r["year"],
            "parse_status": r["parse_status"],
            "parse_error": r["parse_error"],
        }
        if r["parse_status"] in {"completed", "partial"}:
            ready_papers.append(info)
        else:
            skipped_papers.append(info)

    return {
        "scope_type": scope_type,
        "topic_id": topic_id,
        "requested_count": len(rows),
        "covered_count": len(ready_papers),
        "ready_papers": ready_papers,
        "skipped_papers": skipped_papers,
        "ready_paper_ids": [p["id"] for p in ready_papers],
    }


def retrieve_scoped_chunks(
    query: str,
    paper_ids: list[int],
    top_k: int = 8,
    ensure_multi_paper_diversity: bool = True,
) -> list[dict[str, Any]]:
    """
    在严格限定的 `paper_ids` 范围内执行「语义向量 + 关键词重合度」混合检索。
    当涉及多篇论文时，自动执行跨论文保底召回（防止单篇高相似论文垄断全部检索槽位）。
    """
    if not paper_ids:
        return []

    placeholders = ",".join("?" for _ in paper_ids)
    with db_session() as conn:
        rows = conn.execute(
            f"""
            SELECT c.id, c.paper_id, c.page_num, c.chunk_index, c.chunk_type,
                   c.section, c.content, c.embedding_json, c.embedding_model,
                   p.title AS paper_title
            FROM paper_chunks c
            JOIN papers p ON p.id = c.paper_id
            WHERE c.paper_id IN ({placeholders})
            """,
            paper_ids,
        ).fetchall()

    if not rows:
        return []

    # 生成查询向量（同时准备本地哈希向量，防止历史离线块与在线查询维度不同）
    query_vec_api: list[float] = []
    try:
        vecs, _ = ai_client.embed_texts([query])
        if vecs:
            query_vec_api = vecs[0]
    except Exception:
        query_vec_api = []
    query_vec_local = local_fallback_embedding(query)

    scored: list[dict[str, Any]] = []
    for r in rows:
        chunk_vec = json_loads_safe(r["embedding_json"], [])
        if query_vec_api and len(chunk_vec) == len(query_vec_api):
            sem_score = cosine_similarity(query_vec_api, chunk_vec)
        else:
            local_chunk_vec = chunk_vec if len(chunk_vec) == len(query_vec_local) else local_fallback_embedding(r["content"])
            sem_score = cosine_similarity(query_vec_local, local_chunk_vec)

        lex_score = lexical_overlap_score(query, r["content"])
        final_score = 0.72 * sem_score + 0.28 * lex_score
        scored.append(
            {
                "chunk_id": int(r["id"]),
                "paper_id": int(r["paper_id"]),
                "paper_title": r["paper_title"],
                "page_num": int(r["page_num"]),
                "chunk_type": r["chunk_type"],
                "section": r["section"],
                "content": r["content"],
                "score": round(final_score, 4),
            }
        )

    scored.sort(key=lambda x: x["score"], reverse=True)

    if not ensure_multi_paper_diversity or len(paper_ids) <= 1:
        return scored[:top_k]

    # 多篇多样性保障：优先从每篇目标论文取最高分 1 块，再按全局高分补齐至 max(top_k, len(paper_ids))
    selected: list[dict[str, Any]] = []
    seen_chunk_ids: set[int] = set()
    seen_papers: set[int] = set()

    for item in scored:
        pid = item["paper_id"]
        if pid not in seen_papers:
            selected.append(item)
            seen_chunk_ids.add(item["chunk_id"])
            seen_papers.add(pid)

    limit = max(top_k, len(selected))
    for item in scored:
        if len(selected) >= limit:
            break
        if item["chunk_id"] not in seen_chunk_ids:
            selected.append(item)
            seen_chunk_ids.add(item["chunk_id"])

    selected.sort(key=lambda x: x["score"], reverse=True)
    return selected
