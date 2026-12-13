from typing import Any

from app.services.retriever import retrieve_scoped_chunks


def search_paper_content(
    allowed_paper_ids: list[int],
    query: str,
    paper_ids: list[int] | None = None,
    top_k: int = 6,
) -> list[dict[str, Any]]:
    """在当前文件夹限定论文内执行语义向量 + 关键词混合检索，返回带页码定位的原文片段。"""
    scoped_ids = [pid for pid in (paper_ids or allowed_paper_ids) if pid in set(allowed_paper_ids)]
    if not scoped_ids or not query.strip():
        return []
    return retrieve_scoped_chunks(
        query=query,
        paper_ids=scoped_ids,
        top_k=min(max(2, int(top_k)), 16),
        ensure_multi_paper_diversity=(len(scoped_ids) > 1),
    )
