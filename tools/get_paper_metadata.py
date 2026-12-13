from pathlib import Path
from typing import Any

from app.database import db_session


def get_paper_metadata(
    allowed_paper_ids: list[int],
    paper_ids: list[int] | None = None,
) -> list[dict[str, Any]]:
    """获取当前文件夹限定范围内论文的基本元数据与独立保存的主图信息。"""
    target_ids = [pid for pid in (paper_ids or allowed_paper_ids) if pid in set(allowed_paper_ids)]
    if not target_ids:
        return []

    placeholders = ",".join("?" for _ in target_ids)
    with db_session() as conn:
        rows = conn.execute(
            f"""
            SELECT id, title, authors, year, venue, abstract, file_name, page_count,
                   main_figure_path, main_figure_page, main_figure_label, main_figure_caption
            FROM papers
            WHERE id IN ({placeholders})
            ORDER BY id ASC
            """,
            target_ids,
        ).fetchall()

    return [
        {
            "paper_id": int(r["id"]),
            "title": r["title"],
            "authors": r["authors"],
            "year": r["year"],
            "venue": r["venue"],
            "abstract": r["abstract"],
            "file_name": r["file_name"],
            "page_count": int(r["page_count"]),
            "has_main_figure": bool(r["main_figure_path"] and Path(r["main_figure_path"]).exists()),
            "main_figure_page": r["main_figure_page"],
            "main_figure_label": r["main_figure_label"],
            "main_figure_caption": r["main_figure_caption"],
        }
        for r in rows
    ]
