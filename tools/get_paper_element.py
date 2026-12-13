from pathlib import Path
from typing import Any

from app.database import db_session, json_loads_safe


def get_paper_element(
    allowed_paper_ids: list[int],
    paper_id: int,
    element_type: str = "all",
    page_num: int | None = None,
) -> dict[str, Any]:
    """获取指定论文的公式（LaTeX）、图片（含独立保存的核心主图）或实验表格信息。"""
    if paper_id not in set(allowed_paper_ids):
        return {"error": f"论文 P{paper_id} 不在当前文件夹限定范围内"}

    etype = (element_type or "all").lower()
    with db_session() as conn:
        paper = conn.execute(
            """
            SELECT id, title, main_figure_path, main_figure_page, main_figure_label,
                   main_figure_caption, main_figure_analysis_json
            FROM papers
            WHERE id = ?
            """,
            (paper_id,),
        ).fetchone()
        if not paper:
            return {"error": f"论文 P{paper_id} 不存在"}

        sql = "SELECT page_num, figures_tables_json, formulas_json FROM paper_pages WHERE paper_id = ?"
        params: list[Any] = [paper_id]
        if page_num is not None:
            sql += " AND page_num = ?"
            params.append(page_num)
        sql += " ORDER BY page_num ASC"
        pages = conn.execute(sql, params).fetchall()

    result: dict[str, Any] = {
        "paper_id": paper_id,
        "paper_title": paper["title"],
        "main_figure": None,
        "figures_and_tables": [],
        "formulas": [],
    }

    if etype in {"all", "main_figure", "figure"} and paper["main_figure_path"] and Path(paper["main_figure_path"]).exists():
        result["main_figure"] = {
            "page": paper["main_figure_page"],
            "label": paper["main_figure_label"],
            "caption": paper["main_figure_caption"],
            "saved_file": Path(paper["main_figure_path"]).name,
            "analysis": json_loads_safe(paper["main_figure_analysis_json"], {}),
        }

    for pg in pages:
        pno = int(pg["page_num"])
        if etype in {"all", "figure", "table"}:
            for ft in json_loads_safe(pg["figures_tables_json"], []):
                kind = str(ft.get("kind") or "").lower()
                if etype == "table" and "table" not in kind and not str(ft.get("label") or "").lower().startswith(("table", "表")):
                    continue
                if etype == "figure" and ("table" in kind or str(ft.get("label") or "").lower().startswith(("table", "表"))):
                    continue
                result["figures_and_tables"].append({"page": pno, **ft})

        if etype in {"all", "formula"}:
            for fm in json_loads_safe(pg["formulas_json"], []):
                result["formulas"].append({"page": pno, **fm})

    return result
