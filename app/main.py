import json
import mimetypes
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import BackgroundTasks, FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

mimetypes.init()
mimetypes.add_type("application/javascript", ".js")
mimetypes.add_type("application/javascript", ".mjs")

from app.config import UserApiConfig, bind_user_api_config, get_bound_user_api_config, settings
from app.database import db_session, init_db, json_loads_safe, now_iso
from app.prompts import get_prompt_catalog
from app.schemas import (
    AcademicTranslationRequest,
    ComparisonRequest,
    GraphRebuildRequest,
    HighlightCreateRequest,
    MainFigureUpdateRequest,
    NoteCreateRequest,
    NoteQARequest,
    NoteUpdateRequest,
    PaperCropRequest,
    PaperMoveRequest,
    PaperRelationCreateRequest,
    PaperRelationUpdateRequest,
    QARequest,
    RegionActionRequest,
    TopicCreate,
    TopicUpdate,
    UserKeyVerifyRequest,
)
from app.services.ai_client import ai_client
from app.services.analysis_service import (
    answer_scoped_question,
    run_cross_paper_comparison,
    stream_scoped_question,
    stream_translate_paper_selection,
    translate_paper_selection,
)
from app.services.graph_service import (
    create_paper_relation,
    delete_paper_relation,
    get_topic_graph,
    rebuild_topic_graph,
    update_paper_relation,
)
from app.services.notes_service import (
    analyze_cropped_region,
    answer_notes_question,
    create_note,
    create_paper_highlight,
    crop_paper_region,
    delete_note,
    delete_paper_highlight,
    get_note,
    list_notes,
    list_paper_highlights,
    update_note,
)
from app.services.pdf_parser import (
    analyze_main_figure_on_demand,
    delete_paper_completely,
    get_paper_detail,
    import_pdf_to_topic,
    move_paper_to_folder,
    run_paper_parsing_pipeline,
    update_paper_main_figure_manually,
)
from tools import TOOL_SPEC_LIST

STATIC_DIR = Path(__file__).resolve().parent / "static"


@asynccontextmanager
async def lifespan(_: FastAPI):
    init_db()
    yield


app = FastAPI(
    title="科研知识管理与智能研究平台",
    description="面向研究专题的多模态论文解析、结构化抽取、可溯源问答、跨论文联合对比、专题知识图谱与阅读笔记平台",
    version="1.0.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def bind_per_request_user_api_key(request: Request, call_next):
    """
    提取前端用户在自己浏览器中填写并通过请求头透传的个人 API Key（BYOK 模式）：
    不在服务端落地存储，不跨用户共享。
    """
    hdr_key = (request.headers.get("X-User-Api-Key") or "").strip()
    hdr_openai_url = (request.headers.get("X-User-Openai-Base-Url") or "").strip()
    hdr_vlm = (request.headers.get("X-User-Vlm-Model") or "").strip()
    hdr_llm = (request.headers.get("X-User-Llm-Model") or "").strip()
    hdr_ds_url = (request.headers.get("X-User-Dashscope-Url") or "").strip()
    hdr_emb = (request.headers.get("X-User-Embedding-Model") or "").strip()

    user_cfg = None
    if any([hdr_key, hdr_openai_url, hdr_vlm, hdr_llm, hdr_ds_url, hdr_emb]):
        user_cfg = UserApiConfig(
            api_key=hdr_key,
            openai_base_url=hdr_openai_url,
            vlm_model_name=hdr_vlm,
            llm_model_name=hdr_llm,
            dashscope_base_http_api_url=hdr_ds_url,
            embedding_model_name=hdr_emb,
        )

    with bind_user_api_config(user_cfg):
        return await call_next(request)


def _mask_key(key: str) -> str:
    if not key:
        return ""
    if len(key) <= 8:
        return "*" * len(key)
    return f"{key[:4]}{'*' * (len(key) - 8)}{key[-4:]}"


def _safe_bg_parse(paper_id: int, user_cfg: UserApiConfig | None = None) -> None:
    try:
        with bind_user_api_config(user_cfg):
            run_paper_parsing_pipeline(paper_id)
    except Exception:
        pass


# ==================== 1. 用户个人 API Key (BYOK) 与 Agent 提示词预览 ====================

@app.get("/api/settings")
def get_api_settings() -> dict[str, Any]:
    effective_key = settings.get_effective_api_key()
    bound = get_bound_user_api_config()
    return {
        "has_api_key": bool(effective_key),
        "has_user_supplied_key": bool(bound and bound.api_key.strip()),
        "masked_api_key": _mask_key(effective_key),
        "default_openai_base_url": settings.openai_base_url,
        "default_vlm_model_name": settings.vlm_model_name,
        "default_llm_model_name": settings.llm_model_name,
        "default_dashscope_base_http_api_url": settings.dashscope_base_http_api_url,
        "default_embedding_model_name": settings.embedding_model_name,
        "max_vlm_pages_per_paper": settings.max_vlm_pages_per_paper,
    }


@app.post("/api/settings/verify-key")
def verify_user_api_key(payload: UserKeyVerifyRequest) -> dict[str, Any]:
    """在线校验用户自己输入的 API Key 连通性（仅在内存中发起一次轻量请求，绝不写入服务端文件）。"""
    temp_cfg = UserApiConfig(
        api_key=payload.api_key.strip(),
        openai_base_url=(payload.openai_base_url or "").strip(),
        vlm_model_name=(payload.vlm_model_name or "").strip(),
        llm_model_name=(payload.llm_model_name or "").strip(),
        dashscope_base_http_api_url=(payload.dashscope_base_http_api_url or "").strip(),
        embedding_model_name=(payload.embedding_model_name or "").strip(),
    )
    with bind_user_api_config(temp_cfg):
        try:
            reply = ai_client.call_llm_chat(
                user_prompt="请仅回复 OK 两个字母。",
                system_prompt="连通性自检助手",
                temperature=0.0,
            )
            return {
                "valid": True,
                "message": f"个人 API Key 验证通过！模型响应：{reply[:40]}",
            }
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"API Key 校验未通过：{exc}") from exc


@app.get("/api/prompts")
def list_agent_prompts() -> dict[str, Any]:
    """返回平台 6 个标准提示词与 6 个受限 Agent 工具说明。"""
    return {
        "prompts": get_prompt_catalog(),
        "tools": TOOL_SPEC_LIST,
    }


# ==================== 2. Zotero 式领域文献文件夹管理 ====================

@app.get("/api/topics")
def list_topics() -> list[dict[str, Any]]:
    with db_session() as conn:
        rows = conn.execute(
            """
            SELECT t.*,
                   (SELECT COUNT(*) FROM topic_papers tp WHERE tp.topic_id = t.id) AS paper_count,
                   (SELECT COUNT(*) FROM notes n WHERE n.topic_id = t.id) AS note_count
            FROM topics t
            ORDER BY COALESCE(t.parent_id, 0) ASC, t.id ASC
            """
        ).fetchall()
    return [
        {
            "id": int(r["id"]),
            "parent_id": r["parent_id"],
            "name": r["name"],
            "description": r["description"],
            "research_focus": r["research_focus"],
            "tags": json_loads_safe(r["tags_json"], []),
            "paper_count": int(r["paper_count"]),
            "note_count": int(r["note_count"]),
            "created_at": r["created_at"],
            "updated_at": r["updated_at"],
        }
        for r in rows
    ]


@app.post("/api/topics")
def create_topic(payload: TopicCreate) -> dict[str, Any]:
    ts = now_iso()
    with db_session() as conn:
        if payload.parent_id is not None:
            p_row = conn.execute("SELECT id FROM topics WHERE id = ?", (payload.parent_id,)).fetchone()
            if not p_row:
                raise HTTPException(status_code=404, detail="父文件夹不存在")
        cur = conn.execute(
            """
            INSERT INTO topics (parent_id, name, description, research_focus, tags_json, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                payload.parent_id,
                payload.name.strip(),
                payload.description.strip(),
                payload.research_focus.strip(),
                json.dumps(payload.tags, ensure_ascii=False),
                ts,
                ts,
            ),
        )
        topic_id = int(cur.lastrowid)
        row = conn.execute("SELECT * FROM topics WHERE id = ?", (topic_id,)).fetchone()
    return {
        "id": int(row["id"]),
        "parent_id": row["parent_id"],
        "name": row["name"],
        "description": row["description"],
        "research_focus": row["research_focus"],
        "tags": json_loads_safe(row["tags_json"], []),
        "paper_count": 0,
        "note_count": 0,
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


@app.put("/api/topics/{topic_id}")
def edit_topic(topic_id: int, payload: TopicUpdate) -> dict[str, Any]:
    with db_session() as conn:
        existing = conn.execute("SELECT id FROM topics WHERE id = ?", (topic_id,)).fetchone()
        if not existing:
            raise HTTPException(status_code=404, detail="文件夹不存在")
        tags_str = json.dumps(payload.tags, ensure_ascii=False) if payload.tags is not None else None
        conn.execute(
            """
            UPDATE topics
            SET name = COALESCE(?, name),
                description = COALESCE(?, description),
                research_focus = COALESCE(?, research_focus),
                tags_json = COALESCE(?, tags_json),
                updated_at = ?
            WHERE id = ?
            """,
            (
                payload.name.strip() if payload.name is not None else None,
                payload.description.strip() if payload.description is not None else None,
                payload.research_focus.strip() if payload.research_focus is not None else None,
                tags_str,
                now_iso(),
                topic_id,
            ),
        )
    topics = [t for t in list_topics() if t["id"] == topic_id]
    return topics[0]


@app.delete("/api/topics/{topic_id}")
def remove_topic(topic_id: int) -> dict[str, Any]:
    """删除领域文件夹，并同步清理该文件夹及其子文件夹下所有论文的 PDF、主图与派生索引。"""
    with db_session() as conn:
        exists = conn.execute("SELECT id FROM topics WHERE id = ?", (topic_id,)).fetchone()
        if not exists:
            raise HTTPException(status_code=404, detail="文件夹不存在")
        # 递归找出本文件夹及所有子文件夹 ID
        folder_ids = [topic_id]
        idx = 0
        while idx < len(folder_ids):
            children = conn.execute(
                "SELECT id FROM topics WHERE parent_id = ?",
                (folder_ids[idx],),
            ).fetchall()
            folder_ids.extend(int(c["id"]) for c in children)
            idx += 1

        placeholders = ",".join("?" for _ in folder_ids)
        paper_rows = conn.execute(
            f"SELECT id FROM papers WHERE folder_id IN ({placeholders})",
            folder_ids,
        ).fetchall()
        paper_ids = [int(r["id"]) for r in paper_rows]

    for pid in paper_ids:
        delete_paper_completely(pid)

    with db_session() as conn:
        conn.execute("DELETE FROM topics WHERE id = ?", (topic_id,))
    return {"deleted": True, "topic_id": topic_id}


# ==================== 3. 论文管理与多模态解析 ====================

@app.get("/api/papers")
def list_papers(
    topic_id: int | None = Query(default=None),
    keyword: str | None = Query(default=None),
    status: str | None = Query(default=None),
) -> list[dict[str, Any]]:
    params: list[Any] = []
    if topic_id is not None:
        sql = """
            SELECT p.*, sf.research_problem, sf.core_method, sf.dataset, sf.limitations
            FROM topic_papers tp
            JOIN papers p ON p.id = tp.paper_id
            LEFT JOIN paper_structured_fields sf ON sf.paper_id = p.id
            WHERE tp.topic_id = ?
        """
        params.append(topic_id)
    else:
        sql = """
            SELECT p.*, sf.research_problem, sf.core_method, sf.dataset, sf.limitations
            FROM papers p
            LEFT JOIN paper_structured_fields sf ON sf.paper_id = p.id
            WHERE 1 = 1
        """

    if status:
        sql += " AND p.parse_status = ?"
        params.append(status)
    if keyword and keyword.strip():
        kw = f"%{keyword.strip()}%"
        sql += " AND (p.title LIKE ? OR p.authors LIKE ? OR p.abstract LIKE ? OR COALESCE(sf.core_method, '') LIKE ?)"
        params.extend([kw, kw, kw, kw])

    sql += " ORDER BY p.updated_at DESC, p.id DESC"
    with db_session() as conn:
        rows = conn.execute(sql, params).fetchall()

    return [
        {
            "id": int(r["id"]),
            "folder_id": r["folder_id"],
            "title": r["title"],
            "authors": r["authors"],
            "year": r["year"],
            "venue": r["venue"],
            "file_name": r["file_name"],
            "page_count": int(r["page_count"]),
            "has_main_figure": bool(r["main_figure_path"] and Path(r["main_figure_path"]).exists()),
            "main_figure_url": f"/api/papers/{int(r['id'])}/main-figure"
            if (r["main_figure_path"] and Path(r["main_figure_path"]).exists())
            else "",
            "main_figure_label": r["main_figure_label"] or "",
            "main_figure_page": r["main_figure_page"],
            "parse_status": r["parse_status"],
            "parse_mode": r["parse_mode"],
            "parse_progress": r["parse_progress"],
            "parse_error": r["parse_error"],
            "research_problem": r["research_problem"] or "",
            "core_method": r["core_method"] or "",
            "dataset": r["dataset"] or "",
            "limitations": r["limitations"] or "",
            "updated_at": r["updated_at"],
        }
        for r in rows
    ]


@app.post("/api/papers/upload")
async def upload_paper_pdf(
    background_tasks: BackgroundTasks,
    file: UploadFile = File(...),
    topic_id: int = Form(..., description="目标领域文件夹 ID"),
    auto_parse: bool = Form(default=True),
    sync_parse: bool = Form(default=False),
) -> dict[str, Any]:
    fname = file.filename or "paper.pdf"
    if not fname.lower().endswith(".pdf"):
        raise HTTPException(status_code=400, detail="仅支持上传学术 PDF 文件 (.pdf)")

    pdf_bytes = await file.read()
    if not pdf_bytes:
        raise HTTPException(status_code=400, detail="上传的 PDF 文件为空")

    try:
        result = import_pdf_to_topic(file_name=fname, pdf_bytes=pdf_bytes, topic_id=topic_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    paper_id = result["paper_id"]
    duplicate_in_folder = result["reused"]
    captured_user_cfg = get_bound_user_api_config()

    detail = get_paper_detail(paper_id)
    should_parse = auto_parse and (not duplicate_in_folder or (detail and detail["parse_status"] in {"pending", "failed"}))

    if should_parse:
        if sync_parse:
            detail = run_paper_parsing_pipeline(paper_id)
        else:
            background_tasks.add_task(_safe_bg_parse, paper_id, captured_user_cfg)
            detail = get_paper_detail(paper_id)

    return {"paper": detail, "duplicate_in_folder": duplicate_in_folder}


@app.get("/api/papers/{paper_id}")
def read_paper_detail(paper_id: int) -> dict[str, Any]:
    detail = get_paper_detail(paper_id)
    if not detail:
        raise HTTPException(status_code=404, detail="论文不存在")
    return detail


@app.post("/api/papers/{paper_id}/parse")
def trigger_paper_reparse(
    paper_id: int,
    background_tasks: BackgroundTasks,
    sync: bool = Query(default=False),
) -> dict[str, Any]:
    detail = get_paper_detail(paper_id)
    if not detail:
        raise HTTPException(status_code=404, detail="论文不存在")

    captured_user_cfg = get_bound_user_api_config()
    if sync:
        updated = run_paper_parsing_pipeline(paper_id)
        return {"started": True, "sync": True, "paper": updated}

    background_tasks.add_task(_safe_bg_parse, paper_id, captured_user_cfg)
    return {"started": True, "sync": False, "paper_id": paper_id}


@app.get("/api/papers/{paper_id}/main-figure")
def get_paper_main_figure(paper_id: int, download: bool = Query(default=False)):
    """获取或下载单独裁剪保存的论文核心主图 PNG 文件。"""
    with db_session() as conn:
        row = conn.execute(
            "SELECT title, main_figure_path FROM papers WHERE id = ?",
            (paper_id,),
        ).fetchone()
    if not row or not row["main_figure_path"] or not Path(row["main_figure_path"]).exists():
        raise HTTPException(status_code=404, detail="该论文尚未生成或未检测到主图")

    fig_path = Path(row["main_figure_path"])
    if download:
        safe_stem = "".join(ch for ch in row["title"][:40] if ch.isalnum() or ch in (" ", "_", "-")).strip() or f"paper_{paper_id}"
        return FileResponse(
            str(fig_path),
            media_type="image/png",
            filename=f"{safe_stem}_MainFigure.png",
        )
    return FileResponse(str(fig_path), media_type="image/png")


@app.post("/api/papers/{paper_id}/main-figure/analyze")
def analyze_paper_main_figure_endpoint(
    paper_id: int,
    force: bool = Query(default=False),
) -> dict[str, Any]:
    """按需调用 VLM 深度解读论文核心主图并落库缓存，不在上传入库阶段提前消耗时间。"""
    try:
        return analyze_main_figure_on_demand(paper_id=paper_id, force=force)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/papers/{paper_id}/main-figure")
def update_paper_main_figure_endpoint(paper_id: int, payload: MainFigureUpdateRequest) -> dict[str, Any]:
    """手动将指定页面（或归一化区域）重新裁剪并单独保存为该论文的核心主图。"""
    try:
        updated = update_paper_main_figure_manually(
            paper_id=paper_id,
            page_num=payload.page_num,
            bbox_1000=payload.bbox_1000,
            label=payload.label,
            caption=payload.caption,
        )
        return {"updated": True, "paper": updated}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/papers/{paper_id}/move")
def move_paper_endpoint(paper_id: int, payload: PaperMoveRequest) -> dict[str, Any]:
    """普通业务接口：将论文移动到另一个领域文件夹。"""
    try:
        updated = move_paper_to_folder(paper_id=paper_id, target_folder_id=payload.target_folder_id)
        return {"moved": True, "paper": updated}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.delete("/api/papers/{paper_id}")
def delete_paper_endpoint(paper_id: int) -> dict[str, Any]:
    ok = delete_paper_completely(paper_id)
    if not ok:
        raise HTTPException(status_code=404, detail="论文不存在")
    return {"deleted": True, "paper_id": paper_id}


@app.get("/api/papers/{paper_id}/pages/{page_num}/image")
def get_paper_page_image(paper_id: int, page_num: int):
    with db_session() as conn:
        row = conn.execute(
            "SELECT image_path FROM paper_pages WHERE paper_id = ? AND page_num = ?",
            (paper_id, page_num),
        ).fetchone()
    if not row or not row["image_path"] or not Path(row["image_path"]).exists():
        raise HTTPException(status_code=404, detail="页面图像不存在或尚未完成解析")
    return FileResponse(row["image_path"], media_type="image/png")


@app.get("/api/papers/{paper_id}/pdf")
def get_raw_pdf_file(paper_id: int):
    with db_session() as conn:
        row = conn.execute("SELECT pdf_path, file_name FROM papers WHERE id = ?", (paper_id,)).fetchone()
    if not row or not Path(row["pdf_path"]).exists():
        raise HTTPException(status_code=404, detail="原始 PDF 文件不存在")
    return FileResponse(
        row["pdf_path"], media_type="application/pdf", filename=row["file_name"], content_disposition_type="inline"
    )


@app.post("/api/papers/{paper_id}/crop")
def crop_paper_region_endpoint(paper_id: int, payload: PaperCropRequest) -> dict[str, Any]:
    """根据前端 PDF 矩形框选区域裁剪高清图片并提取区域底层文本。"""
    try:
        return crop_paper_region(
            paper_id=paper_id,
            page_num=payload.page_num,
            bbox_1000=payload.bbox_1000,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/crops/{file_name}")
def get_cropped_image(file_name: str):
    safe_name = Path(file_name).name
    if safe_name != file_name:
        raise HTTPException(status_code=400, detail="非法文件名")
    target = settings.crop_img_dir / safe_name
    if not target.exists():
        raise HTTPException(status_code=404, detail="裁剪图片不存在")
    return FileResponse(str(target), media_type="image/png")


@app.get("/api/papers/{paper_id}/highlights")
def get_paper_highlights_endpoint(paper_id: int) -> list[dict[str, Any]]:
    return list_paper_highlights(paper_id)


@app.post("/api/papers/{paper_id}/highlights")
def create_paper_highlight_endpoint(paper_id: int, payload: HighlightCreateRequest) -> dict[str, Any]:
    try:
        return create_paper_highlight(
            paper_id=paper_id,
            page_num=payload.page_num,
            selection_mode=payload.selection_mode,
            selected_text=payload.selected_text,
            rects=payload.rects,
            color=payload.color,
            note_id=payload.note_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.delete("/api/highlights/{highlight_id}")
def delete_paper_highlight_endpoint(highlight_id: int) -> dict[str, Any]:
    ok = delete_paper_highlight(highlight_id)
    if not ok:
        raise HTTPException(status_code=404, detail="高亮不存在")
    return {"deleted": True, "highlight_id": highlight_id}


# ==================== 4. 智能阅读、个人笔记与跨论文智能分析 ====================

def _sse_response(event_iter, bound_cfg: UserApiConfig | None) -> StreamingResponse:
    def _gen():
        it = iter(event_iter)
        while True:
            err_msg = None
            with bind_user_api_config(bound_cfg):
                try:
                    item = next(it)
                except StopIteration:
                    break
                except Exception as exc:
                    err_msg = str(exc)
            if err_msg is not None:
                err_data = json.dumps({"message": err_msg}, ensure_ascii=False)
                yield f"event: error\ndata: {err_data}\n\n"
                break
            ev = item.get("event", "message")
            data = json.dumps(item.get("data", {}), ensure_ascii=False)
            yield f"event: {ev}\ndata: {data}\n\n"

    return StreamingResponse(
        _gen(),
        media_type="text/event-stream; charset=utf-8",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@app.post("/api/reading/translate")
def academic_translate_endpoint(payload: AcademicTranslationRequest) -> dict[str, Any]:
    """智能阅读功能：论文选区学术翻译（调用 `prompts/academic_translation.md`）。"""
    return translate_paper_selection(
        text=payload.text,
        paper_id=payload.paper_id,
        page_num=payload.page_num,
        target_lang=payload.target_lang,
    )


@app.post("/api/reading/translate/stream")
def academic_translate_stream_endpoint(payload: AcademicTranslationRequest) -> StreamingResponse:
    """SSE 流式学术翻译接口。"""
    bound_cfg = get_bound_user_api_config()
    return _sse_response(
        stream_translate_paper_selection(
            text=payload.text,
            paper_id=payload.paper_id,
            page_num=payload.page_num,
            target_lang=payload.target_lang,
        ),
        bound_cfg,
    )


@app.post("/api/reading/region-action")
def region_action_endpoint(payload: RegionActionRequest) -> dict[str, Any]:
    """智能阅读功能：针对 PDF 矩形框选裁剪区域执行多模态翻译或深度讲解。"""
    try:
        return analyze_cropped_region(
            paper_id=payload.paper_id,
            page_num=payload.page_num,
            bbox_1000=payload.bbox_1000,
            action=payload.action,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/analysis/qa/stream")
def qa_stream_endpoint(payload: QARequest) -> StreamingResponse:
    """SSE 流式问答接口（Agent 自主判断是否检索 + 逐字输出 Markdown + 结尾附核验出处）。"""
    bound_cfg = get_bound_user_api_config()
    return _sse_response(
        stream_scoped_question(
            question=payload.question,
            scope_type=payload.scope_type,
            topic_id=payload.topic_id,
            paper_ids=payload.paper_ids,
            focus_page=payload.focus_page,
            include_notes=payload.include_notes,
            reset_history=payload.reset_history,
            top_k=payload.top_k,
        ),
        bound_cfg,
    )


@app.post("/api/analysis/qa")
def qa_endpoint(payload: QARequest) -> dict[str, Any]:
    """单篇方法/公式/图表问答 与 文件夹内 RAG 溯源问答（Orchestrator + 6 Tools + `paper_qa.md`）。"""
    try:
        return answer_scoped_question(
            question=payload.question,
            scope_type=payload.scope_type,
            topic_id=payload.topic_id,
            paper_ids=payload.paper_ids,
            focus_page=payload.focus_page,
            include_notes=payload.include_notes,
            top_k=payload.top_k,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/notes")
def list_notes_endpoint(
    topic_id: int | None = Query(default=None),
    paper_id: int | None = Query(default=None),
    source_type: str | None = Query(default=None),
    keyword: str | None = Query(default=None),
) -> list[dict[str, Any]]:
    return list_notes(
        topic_id=topic_id,
        paper_id=paper_id,
        source_type=source_type,
        keyword=keyword,
    )


@app.post("/api/notes")
def create_note_endpoint(payload: NoteCreateRequest) -> dict[str, Any]:
    try:
        return create_note(
            title=payload.title,
            content_markdown=payload.content_markdown,
            source_type=payload.source_type,
            selection_mode=payload.selection_mode,
            topic_id=payload.topic_id,
            paper_id=payload.paper_id,
            paper_ids=payload.paper_ids,
            page_num=payload.page_num,
            selected_text=payload.selected_text,
            question=payload.question,
            crop_image_url=payload.crop_image_url,
            bbox_1000=payload.bbox_1000,
            citations=payload.citations,
            tags=payload.tags,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/notes/{note_id}")
def get_note_endpoint(note_id: int) -> dict[str, Any]:
    note = get_note(note_id)
    if not note:
        raise HTTPException(status_code=404, detail="笔记不存在")
    return note


@app.put("/api/notes/{note_id}")
def update_note_endpoint(note_id: int, payload: NoteUpdateRequest) -> dict[str, Any]:
    fields_set = payload.model_fields_set
    try:
        return update_note(
            note_id=note_id,
            title=payload.title,
            content_markdown=payload.content_markdown,
            topic_id=payload.topic_id,
            paper_id=payload.paper_id,
            page_num=payload.page_num,
            tags=payload.tags,
            update_topic_id="topic_id" in fields_set,
            update_paper_id="paper_id" in fields_set,
            update_page_num="page_num" in fields_set,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.delete("/api/notes/{note_id}")
def delete_note_endpoint(note_id: int) -> dict[str, Any]:
    ok = delete_note(note_id)
    if not ok:
        raise HTTPException(status_code=404, detail="笔记不存在")
    return {"deleted": True, "note_id": note_id}


@app.post("/api/notes/qa")
def notes_qa_endpoint(payload: NoteQARequest) -> dict[str, Any]:
    """基于个人笔记与关联原文证据进行联合 RAG 问答。"""
    try:
        return answer_notes_question(
            question=payload.question,
            topic_id=payload.topic_id,
            note_ids=payload.note_ids,
            include_paper_evidence=payload.include_paper_evidence,
            top_k=payload.top_k,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/analysis/compare")
def compare_endpoint(payload: ComparisonRequest) -> dict[str, Any]:
    """核心创新功能：基于 9 大统一语义字段与原文证据链的多论文对比及实验可比性分析（支持结果缓存与强制刷新）。"""
    try:
        return run_cross_paper_comparison(
            scope_type=payload.scope_type,
            topic_id=payload.topic_id,
            paper_ids=payload.paper_ids,
            focus_aspect=payload.focus_aspect,
            force_refresh=payload.force_refresh,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/analysis/history")
def list_qa_history(topic_id: int | None = Query(default=None), limit: int = Query(default=20, le=100)) -> list[dict[str, Any]]:
    with db_session() as conn:
        topic_map = {
            int(t["id"]): t["name"]
            for t in conn.execute("SELECT id, name FROM topics").fetchall()
        }
        if topic_id is not None:
            rows = conn.execute(
                "SELECT * FROM qa_history WHERE topic_id = ? ORDER BY id DESC LIMIT ?",
                (topic_id, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM qa_history ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
    return [
        {
            "id": int(r["id"]),
            "topic_id": r["topic_id"],
            "topic_name": topic_map.get(int(r["topic_id"]), "未指定专题") if r["topic_id"] is not None else "全局范围",
            "scope_type": r["scope_type"],
            "paper_ids": json_loads_safe(r["paper_ids_json"], []),
            "question": r["question"],
            "answer_markdown": r["answer"],
            "agent_trace": json_loads_safe(r["agent_trace_json"], {}),
            "citations": json_loads_safe(r["citations_json"], []),
            "verification": json_loads_safe(r["verification_summary_json"], {}),
            "coverage": json_loads_safe(r["coverage_json"], {}),
            "mode": r["mode"],
            "created_at": r["created_at"],
        }
        for r in rows
    ]


# ==================== 4.5 专题论文亲疏关系图谱（单底图 · 四视角 · 人工纠错防覆盖） ====================


@app.get("/api/topics/{topic_id}/graph")
def get_topic_graph_endpoint(topic_id: int) -> dict[str, Any]:
    try:
        return get_topic_graph(topic_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.post("/api/topics/{topic_id}/graph/rebuild")
def rebuild_topic_graph_endpoint(
    topic_id: int,
    payload: GraphRebuildRequest | None = None,
) -> dict[str, Any]:
    req = payload or GraphRebuildRequest()
    try:
        return rebuild_topic_graph(
            topic_id=topic_id,
            use_llm=req.use_llm,
            min_strength=req.min_strength,
        )
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.post("/api/topics/{topic_id}/graph/relations")
def create_paper_relation_endpoint(
    topic_id: int,
    payload: PaperRelationCreateRequest,
) -> dict[str, Any]:
    try:
        return create_paper_relation(
            topic_id=topic_id,
            source_paper_id=payload.source_paper_id,
            target_paper_id=payload.target_paper_id,
            relation_category=payload.relation_category,
            relation_label=payload.relation_label,
            is_directed=payload.is_directed,
            strength=payload.strength,
            rationale=payload.rationale,
            evidence_page=payload.evidence_page,
            evidence_snippet=payload.evidence_snippet,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.patch("/api/topics/{topic_id}/graph/relations/{relation_id}")
def update_paper_relation_endpoint(
    topic_id: int,
    relation_id: int,
    payload: PaperRelationUpdateRequest,
) -> dict[str, Any]:
    try:
        return update_paper_relation(
            topic_id=topic_id,
            relation_id=relation_id,
            source_paper_id=payload.source_paper_id,
            target_paper_id=payload.target_paper_id,
            relation_category=payload.relation_category,
            relation_label=payload.relation_label,
            is_directed=payload.is_directed,
            strength=payload.strength,
            rationale=payload.rationale,
            evidence_page=payload.evidence_page,
            evidence_snippet=payload.evidence_snippet,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.delete("/api/topics/{topic_id}/graph/relations/{relation_id}")
def delete_paper_relation_endpoint(topic_id: int, relation_id: int) -> dict[str, Any]:
    try:
        return delete_paper_relation(topic_id=topic_id, relation_id=relation_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


# ==================== 5. 前端静态界面托管 ====================

if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.get("/")
def serve_index():
    index_file = STATIC_DIR / "index.html"
    if not index_file.exists():
        return {"message": "科研知识管理与智能研究平台 API 已启动，前端资源构建中。"}
    return FileResponse(str(index_file))
