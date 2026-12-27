import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from app.config import settings


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def get_connection(db_path: Path | None = None) -> sqlite3.Connection:
    target = db_path or settings.db_path
    target.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(target), timeout=30.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("PRAGMA journal_mode = WAL;")
    conn.execute("PRAGMA busy_timeout = 30000;")
    return conn


@contextmanager
def db_session(db_path: Path | None = None) -> Iterator[sqlite3.Connection]:
    conn = get_connection(db_path)
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS topics (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    parent_id INTEGER,
    name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    research_focus TEXT NOT NULL DEFAULT '',
    tags_json TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY (parent_id) REFERENCES topics(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS papers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    folder_id INTEGER,
    title TEXT NOT NULL,
    authors TEXT NOT NULL DEFAULT '',
    year TEXT NOT NULL DEFAULT '',
    venue TEXT NOT NULL DEFAULT '',
    abstract TEXT NOT NULL DEFAULT '',
    file_name TEXT NOT NULL,
    file_hash TEXT NOT NULL,
    pdf_path TEXT NOT NULL,
    page_count INTEGER NOT NULL DEFAULT 0,
    main_figure_path TEXT NOT NULL DEFAULT '',
    main_figure_page INTEGER,
    main_figure_label TEXT NOT NULL DEFAULT '',
    main_figure_caption TEXT NOT NULL DEFAULT '',
    main_figure_bbox_json TEXT NOT NULL DEFAULT '[]',
    main_figure_analysis_json TEXT NOT NULL DEFAULT '{}',
    parse_status TEXT NOT NULL DEFAULT 'pending',
    parse_mode TEXT NOT NULL DEFAULT 'pending',
    parse_progress TEXT NOT NULL DEFAULT '',
    parse_error TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (folder_id, file_hash),
    FOREIGN KEY (folder_id) REFERENCES topics(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS topic_papers (
    topic_id INTEGER NOT NULL,
    paper_id INTEGER NOT NULL,
    added_at TEXT NOT NULL,
    PRIMARY KEY (topic_id, paper_id),
    FOREIGN KEY (topic_id) REFERENCES topics(id) ON DELETE CASCADE,
    FOREIGN KEY (paper_id) REFERENCES papers(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS paper_pages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    paper_id INTEGER NOT NULL,
    page_num INTEGER NOT NULL,
    image_path TEXT NOT NULL DEFAULT '',
    raw_pdf_text TEXT NOT NULL DEFAULT '',
    vlm_markdown TEXT NOT NULL DEFAULT '',
    layout_blocks_json TEXT NOT NULL DEFAULT '[]',
    figures_tables_json TEXT NOT NULL DEFAULT '[]',
    formulas_json TEXT NOT NULL DEFAULT '[]',
    parse_source TEXT NOT NULL DEFAULT 'pdf_text',
    UNIQUE (paper_id, page_num),
    FOREIGN KEY (paper_id) REFERENCES papers(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS paper_structured_fields (
    paper_id INTEGER PRIMARY KEY,
    research_problem TEXT NOT NULL DEFAULT '未提取',
    motivation TEXT NOT NULL DEFAULT '未提取',
    core_method TEXT NOT NULL DEFAULT '未提取',
    innovation TEXT NOT NULL DEFAULT '未提取',
    architecture TEXT NOT NULL DEFAULT '未提取',
    dataset TEXT NOT NULL DEFAULT '未报告',
    evaluation TEXT NOT NULL DEFAULT '未报告',
    advantages TEXT NOT NULL DEFAULT '未提取',
    limitations TEXT NOT NULL DEFAULT '未报告',
    summary_markdown TEXT NOT NULL DEFAULT '',
    field_evidences_json TEXT NOT NULL DEFAULT '{}',
    extraction_mode TEXT NOT NULL DEFAULT 'pending',
    updated_at TEXT NOT NULL,
    FOREIGN KEY (paper_id) REFERENCES papers(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS paper_chunks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    paper_id INTEGER NOT NULL,
    page_num INTEGER NOT NULL,
    chunk_index INTEGER NOT NULL,
    chunk_type TEXT NOT NULL DEFAULT 'text',
    section TEXT NOT NULL DEFAULT '',
    content TEXT NOT NULL,
    embedding_json TEXT NOT NULL DEFAULT '[]',
    embedding_model TEXT NOT NULL DEFAULT '',
    FOREIGN KEY (paper_id) REFERENCES papers(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_chunks_paper_page ON paper_chunks(paper_id, page_num);

CREATE TABLE IF NOT EXISTS qa_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    topic_id INTEGER,
    scope_type TEXT NOT NULL,
    paper_ids_json TEXT NOT NULL DEFAULT '[]',
    question TEXT NOT NULL,
    answer TEXT NOT NULL,
    agent_trace_json TEXT NOT NULL DEFAULT '{}',
    citations_json TEXT NOT NULL DEFAULT '[]',
    verification_summary_json TEXT NOT NULL DEFAULT '{}',
    coverage_json TEXT NOT NULL DEFAULT '{}',
    mode TEXT NOT NULL DEFAULT 'api',
    created_at TEXT NOT NULL,
    FOREIGN KEY (topic_id) REFERENCES topics(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS notes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    topic_id INTEGER,
    paper_id INTEGER,
    paper_ids_json TEXT NOT NULL DEFAULT '[]',
    page_num INTEGER,
    source_type TEXT NOT NULL DEFAULT 'manual',
    selection_mode TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL,
    content_markdown TEXT NOT NULL DEFAULT '',
    selected_text TEXT NOT NULL DEFAULT '',
    question TEXT NOT NULL DEFAULT '',
    crop_image_path TEXT NOT NULL DEFAULT '',
    bbox_json TEXT NOT NULL DEFAULT '[]',
    citations_json TEXT NOT NULL DEFAULT '[]',
    tags_json TEXT NOT NULL DEFAULT '[]',
    embedding_json TEXT NOT NULL DEFAULT '[]',
    embedding_model TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY (topic_id) REFERENCES topics(id) ON DELETE CASCADE,
    FOREIGN KEY (paper_id) REFERENCES papers(id) ON DELETE SET NULL
);

CREATE INDEX IF NOT EXISTS idx_notes_topic ON notes(topic_id);
CREATE INDEX IF NOT EXISTS idx_notes_paper ON notes(paper_id);

CREATE TABLE IF NOT EXISTS paper_highlights (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    paper_id INTEGER NOT NULL,
    page_num INTEGER NOT NULL,
    selection_mode TEXT NOT NULL DEFAULT 'text',
    selected_text TEXT NOT NULL DEFAULT '',
    rects_json TEXT NOT NULL DEFAULT '[]',
    color TEXT NOT NULL DEFAULT 'amber',
    note_id INTEGER,
    created_at TEXT NOT NULL,
    FOREIGN KEY (paper_id) REFERENCES papers(id) ON DELETE CASCADE,
    FOREIGN KEY (note_id) REFERENCES notes(id) ON DELETE SET NULL
);

CREATE INDEX IF NOT EXISTS idx_highlights_paper_page ON paper_highlights(paper_id, page_num);

CREATE TABLE IF NOT EXISTS paper_relations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    topic_id INTEGER NOT NULL,
    source_paper_id INTEGER NOT NULL,
    target_paper_id INTEGER NOT NULL,
    relation_category TEXT NOT NULL DEFAULT 'association',
    relation_label TEXT NOT NULL DEFAULT '语义相关',
    is_directed INTEGER NOT NULL DEFAULT 0,
    strength REAL NOT NULL DEFAULT 0.0,
    breakdown_json TEXT NOT NULL DEFAULT '{}',
    rationale TEXT NOT NULL DEFAULT '',
    evidence_page INTEGER,
    evidence_snippet TEXT NOT NULL DEFAULT '',
    is_manual INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (topic_id, source_paper_id, target_paper_id),
    FOREIGN KEY (topic_id) REFERENCES topics(id) ON DELETE CASCADE,
    FOREIGN KEY (source_paper_id) REFERENCES papers(id) ON DELETE CASCADE,
    FOREIGN KEY (target_paper_id) REFERENCES papers(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_paper_relations_topic
    ON paper_relations(topic_id, strength DESC);

CREATE TABLE IF NOT EXISTS comparison_cache (
    cache_key TEXT PRIMARY KEY,
    topic_id INTEGER,
    result_json TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY (topic_id) REFERENCES topics(id) ON DELETE CASCADE
);
"""


def init_db(db_path: Path | None = None) -> None:
    with db_session(db_path) as conn:
        sf_cols = {
            row["name"] for row in conn.execute("PRAGMA table_info(paper_structured_fields)").fetchall()
        }
        if sf_cols and "core_method" not in sf_cols:
            conn.execute("DROP TABLE IF EXISTS paper_structured_fields;")

        qa_cols = {
            row["name"] for row in conn.execute("PRAGMA table_info(qa_history)").fetchall()
        }
        if qa_cols and "agent_trace_json" not in qa_cols:
            conn.execute("ALTER TABLE qa_history ADD COLUMN agent_trace_json TEXT NOT NULL DEFAULT '{}';")

        existing_paper_cols = {
            row["name"] for row in conn.execute("PRAGMA table_info(papers)").fetchall()
        }
        if existing_paper_cols and "main_figure_path" not in existing_paper_cols:
            count_row = conn.execute("SELECT COUNT(*) AS cnt FROM papers").fetchone()
            if count_row and int(count_row["cnt"]) == 0:
                conn.executescript(
                    "DROP TABLE IF EXISTS topic_papers; DROP TABLE IF EXISTS papers; DROP TABLE IF EXISTS topics;"
                )
        topic_cols = {row["name"] for row in conn.execute("PRAGMA table_info(topics)")}
        if topic_cols and "parent_id" not in topic_cols:
            conn.execute(
                "ALTER TABLE topics ADD COLUMN parent_id INTEGER REFERENCES topics(id) ON DELETE CASCADE"
            )

        notes_cols = {row["name"] for row in conn.execute("PRAGMA table_info(notes)")}
        migrated_legacy_notes = False
        if notes_cols and "content_markdown" not in notes_cols:
            conn.execute("PRAGMA legacy_alter_table = ON;")
            conn.execute("ALTER TABLE notes RENAME TO notes_legacy_backup;")
            conn.execute("PRAGMA legacy_alter_table = OFF;")
            migrated_legacy_notes = True

        # 若历史迁移曾导致 paper_highlights 外键指向临时表，安全重建并保留已有高亮
        hl_sql_row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='paper_highlights'"
        ).fetchone()
        repair_highlights_fk = bool(hl_sql_row and "notes_legacy_backup" in (hl_sql_row["sql"] or ""))
        if repair_highlights_fk:
            conn.execute("PRAGMA legacy_alter_table = ON;")
            conn.execute("ALTER TABLE paper_highlights RENAME TO paper_highlights_fk_backup;")
            conn.execute("PRAGMA legacy_alter_table = OFF;")

        conn.executescript(SCHEMA_SQL)

        if migrated_legacy_notes:
            conn.execute(
                """
                INSERT INTO notes (
                    id, topic_id, paper_id, paper_ids_json, page_num, source_type, selection_mode,
                    title, content_markdown, selected_text, question, crop_image_path,
                    bbox_json, citations_json, tags_json, embedding_json, embedding_model,
                    created_at, updated_at
                )
                SELECT
                    id,
                    topic_id,
                    paper_id,
                    CASE WHEN paper_id IS NOT NULL THEN '[' || paper_id || ']' ELSE '[]' END,
                    linked_page,
                    'manual',
                    '',
                    title,
                    COALESCE(content, ''),
                    COALESCE(linked_quote, ''),
                    '',
                    '',
                    '[]',
                    COALESCE(citations_json, '[]'),
                    COALESCE(tags_json, '[]'),
                    '[]',
                    '',
                    created_at,
                    updated_at
                FROM notes_legacy_backup;
                """
            )
            conn.execute("DROP TABLE notes_legacy_backup;")

        if repair_highlights_fk:
            conn.execute(
                """
                INSERT INTO paper_highlights (
                    id, paper_id, page_num, selection_mode, selected_text, rects_json, color, note_id, created_at
                )
                SELECT
                    id, paper_id, page_num, selection_mode, selected_text, rects_json, color, note_id, created_at
                FROM paper_highlights_fk_backup;
                """
            )
            conn.execute("DROP TABLE paper_highlights_fk_backup;")


def json_loads_safe(raw: str | None, default: Any) -> Any:
    if not raw:
        return default
    try:
        return json.loads(raw)
    except Exception:
        return default
