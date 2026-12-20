from typing import Any

from app.database import db_session, json_loads_safe


def get_paper_content(
    allowed_paper_ids: list[int],
    paper_id: int,
    section_keyword: str | None = None,
    page_num: int | None = None,
) -> dict[str, Any]:
    """获取单篇论文全文核心内容、指定页码或指定章节的原文内容。"""
    if paper_id not in set(allowed_paper_ids):
        return {"error": f"论文 P{paper_id} 不在当前文件夹限定范围内"}

    with db_session() as conn:
        p_row = conn.execute("SELECT id, title, page_count FROM papers WHERE id = ?", (paper_id,)).fetchone()
        if not p_row:
            return {"error": f"论文 P{paper_id} 不存在"}

        if page_num is not None:
            pages = conn.execute(
                "SELECT page_num, vlm_markdown, layout_blocks_json FROM paper_pages WHERE paper_id = ? AND page_num = ?",
                (paper_id, page_num),
            ).fetchall()
        else:
            pages = conn.execute(
                "SELECT page_num, vlm_markdown, layout_blocks_json FROM paper_pages WHERE paper_id = ? ORDER BY page_num ASC",
                (paper_id,),
            ).fetchall()

    matched_segments: list[dict[str, Any]] = []
    kw_low = (section_keyword or "").strip().lower()

    for pg in pages:
        pno = int(pg["page_num"])
        if kw_low:
            blocks = json_loads_safe(pg["layout_blocks_json"], [])
            sec_texts = [
                blk.get("content", "")
                for blk in blocks
                if blk.get("block_type") not in {"rotated_text", "figure_text"} and any(
                    kw_low in str(section).lower()
                    for section in (blk.get("section_path") or [blk.get("section") or ""])
                )
            ]
            if sec_texts:
                matched_segments.append(
                    {
                        "page": pno,
                        "section": section_keyword,
                        "content": "\n".join(sec_texts),
                    }
                )
        else:
            matched_segments.append(
                {
                    "page": pno,
                    "section": f"Page {pno}",
                    "content": pg["vlm_markdown"] or "",
                }
            )

    return {
        "paper_id": paper_id,
        "paper_title": p_row["title"],
        "segments": matched_segments,
    }
