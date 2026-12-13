from typing import Any

from app.database import db_session


def search_papers(
    folder_id: int | None,
    allowed_paper_ids: list[int],
    keyword: str = "",
) -> list[dict[str, Any]]:
    """检索当前文件夹内的论文列表。"""
    if not allowed_paper_ids and folder_id is None:
        return []

    params: list[Any] = []
    if allowed_paper_ids:
        placeholders = ",".join("?" for _ in allowed_paper_ids)
        sql = f"""
            SELECT p.id, p.title, p.authors, p.year, p.venue, p.page_count, p.parse_status,
                   COALESCE(sf.research_problem, '') AS research_problem,
                   COALESCE(sf.core_method, '') AS core_method
            FROM papers p
            LEFT JOIN paper_structured_fields sf ON sf.paper_id = p.id
            WHERE p.id IN ({placeholders})
        """
        params.extend(allowed_paper_ids)
    else:
        sql = """
            SELECT p.id, p.title, p.authors, p.year, p.venue, p.page_count, p.parse_status,
                   COALESCE(sf.research_problem, '') AS research_problem,
                   COALESCE(sf.core_method, '') AS core_method
            FROM topic_papers tp
            JOIN papers p ON p.id = tp.paper_id
            LEFT JOIN paper_structured_fields sf ON sf.paper_id = p.id
            WHERE tp.topic_id = ?
        """
        params.append(folder_id)

    if keyword and keyword.strip():
        kw = f"%{keyword.strip()}%"
        sql += " AND (p.title LIKE ? OR p.authors LIKE ? OR COALESCE(sf.core_method, '') LIKE ? OR COALESCE(sf.research_problem, '') LIKE ?)"
        params.extend([kw, kw, kw, kw])

    sql += " ORDER BY p.id ASC"
    with db_session() as conn:
        rows = conn.execute(sql, params).fetchall()

    return [
        {
            "paper_id": int(r["id"]),
            "title": r["title"],
            "authors": r["authors"],
            "year": r["year"],
            "venue": r["venue"],
            "page_count": int(r["page_count"]),
            "parse_status": r["parse_status"],
            "research_problem": r["research_problem"],
            "core_method": r["core_method"],
        }
        for r in rows
    ]
