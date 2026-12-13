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
    conn = sqlite3.connect(str(target), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("PRAGMA journal_mode = WAL;")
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
        conn.executescript(SCHEMA_SQL)


def json_loads_safe(raw: str | None, default: Any) -> Any:
    if not raw:
        return default
    try:
        return json.loads(raw)
    except Exception:
        return default
