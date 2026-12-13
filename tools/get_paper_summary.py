from pathlib import Path
from typing import Any

from app.database import db_session, json_loads_safe


def get_paper_summary(
    allowed_paper_ids: list[int],
    paper_ids: list[int] | None = None,
) -> list[dict[str, Any]]:
    """获取已经生成并缓存的结构化论文摘要（9 大统一语义字段 + 原文证据链 + 结构化总结）。"""
    target_ids = [pid for pid in (paper_ids or allowed_paper_ids) if pid in set(allowed_paper_ids)]
    if not target_ids:
        return []

    placeholders = ",".join("?" for _ in target_ids)
    with db_session() as conn:
        rows = conn.execute(
            f"""
            SELECT p.id, p.title, p.authors, p.year, p.venue,
                   p.main_figure_path, p.main_figure_page, p.main_figure_label, p.main_figure_caption,
                   sf.research_problem, sf.motivation, sf.core_method, sf.innovation,
                   sf.architecture, sf.dataset, sf.evaluation, sf.advantages, sf.limitations,
                   sf.summary_markdown, sf.field_evidences_json
            FROM papers p
            LEFT JOIN paper_structured_fields sf ON sf.paper_id = p.id
            WHERE p.id IN ({placeholders})
            ORDER BY p.id ASC
            """,
            target_ids,
        ).fetchall()

    summaries: list[dict[str, Any]] = []
    for r in rows:
        pid = int(r["id"])
        has_mf = bool(r["main_figure_path"] and Path(r["main_figure_path"]).exists())
        summaries.append(
            {
                "paper_id": pid,
                "title": r["title"],
                "authors": r["authors"],
                "year": r["year"],
                "venue": r["venue"],
                "has_main_figure": has_mf,
                "main_figure_url": f"/api/papers/{pid}/main-figure" if has_mf else "",
                "main_figure_page": r["main_figure_page"],
                "main_figure_label": r["main_figure_label"] or "",
                "main_figure_caption": r["main_figure_caption"] or "",
                "research_problem": r["research_problem"] or "未提取",
                "motivation": r["motivation"] or "未提取",
                "core_method": r["core_method"] or "未提取",
                "innovation": r["innovation"] or "未提取",
                "architecture": r["architecture"] or "未提取",
                "dataset": r["dataset"] or "未报告",
                "evaluation": r["evaluation"] or "未报告",
                "advantages": r["advantages"] or "未提取",
                "limitations": r["limitations"] or "未报告",
                "summary_markdown": r["summary_markdown"] or "",
                "field_evidences": json_loads_safe(r["field_evidences_json"], {}),
            }
        )
    return summaries
