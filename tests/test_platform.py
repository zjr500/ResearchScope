from http import HTTPStatus
from pathlib import Path
from types import SimpleNamespace
import json
import pymupdf as fitz
import pytest
from fastapi.testclient import TestClient

from app.config import settings
from app.database import db_session, init_db
from app.main import app
from app.services.verifier import verify_citations_and_answer
from tools.get_paper_content import get_paper_content
from tools.get_paper_element import get_paper_element


def _make_sample_pdf_bytes(title: str, method_name: str, dataset_name: str, metric_text: str) -> bytes:
    """使用 PyMuPDF 动态生成包含双栏章节、图表题注与实验数据的两页学术测试 PDF。"""
    doc = fitz.open()

    p1 = doc.new_page(width=595, height=842)
    p1.insert_text((60, 65), title, fontsize=15)
    p1.insert_text((60, 105), "Abstract", fontsize=12)
    p1.insert_textbox(
        fitz.Rect(60, 120, 535, 220),
        f"This paper addresses the challenge of long-horizon context retention in autonomous agents. "
        f"We propose {method_name}, a hierarchical memory indexing architecture.",
        fontsize=10,
    )
    p1.insert_text((60, 240), "1 Introduction", fontsize=12)
    p1.insert_textbox(
        fitz.Rect(60, 258, 285, 460),
        f"However, existing agent memory systems suffer from severe retrieval latency. "
        f"Our main contribution is designing {method_name} to unify episodic and semantic memory.",
        fontsize=10,
    )
    p1.insert_text((310, 240), "2 Methodology", fontsize=12)
    p1.insert_textbox(
        fitz.Rect(310, 258, 535, 460),
        f"We propose {method_name} which dynamically updates key-value memory slots.",
        fontsize=10,
    )
    p1.insert_text((60, 490), f"Figure 1: Overall architecture of {method_name} module.", fontsize=10)

    p2 = doc.new_page(width=595, height=842)
    p2.insert_text((60, 65), "3 Experiments", fontsize=12)
    p2.insert_textbox(
        fitz.Rect(60, 85, 535, 220),
        f"We evaluated our framework on the {dataset_name} benchmark dataset using {metric_text}. "
        f"Baseline models are trained on 4 A100 GPUs. Our {method_name} outperforms baselines by 8.4%.",
        fontsize=10,
    )
    p2.insert_text((60, 240), f"Table 1: Main comparison results on {dataset_name}.", fontsize=10)
    p2.insert_text((60, 285), "4 Limitations", fontsize=12)
    p2.insert_textbox(
        fitz.Rect(60, 305, 535, 410),
        "A key limitation is that frequent memory consolidation increases token cost under streaming tasks.",
        fontsize=10,
    )

    pdf_bytes = doc.tobytes()
    doc.close()
    return pdf_bytes


@pytest.fixture()
def isolated_client(tmp_path, monkeypatch):
    """隔离测试数据库与文件存储目录，确保不污染正式环境数据。"""
    storage_dir = tmp_path / "storage"
    storage_dir.mkdir(parents=True, exist_ok=True)
    db_path = storage_dir / "test_platform.db"

    monkeypatch.setattr(settings, "storage_dir", storage_dir)
    monkeypatch.setattr(settings, "db_path", db_path)
    monkeypatch.setattr(settings, "dashscope_api_key", "")
    monkeypatch.setenv("DASHSCOPE_API_KEY", "")

    init_db(db_path)
    with TestClient(app) as client:
        yield client


def test_startup_migrates_existing_flat_folders(tmp_path, monkeypatch):
    db_path = tmp_path / "legacy.db"
    monkeypatch.setattr(settings, "storage_dir", tmp_path)
    monkeypatch.setattr(settings, "db_path", db_path)
    with db_session(db_path) as conn:
        conn.executescript(
            """
            CREATE TABLE topics (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                description TEXT NOT NULL DEFAULT '',
                research_focus TEXT NOT NULL DEFAULT '',
                tags_json TEXT NOT NULL DEFAULT '[]',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            INSERT INTO topics (id, name, created_at, updated_at)
            VALUES (7, 'Existing folder', '2026-01-01', '2026-01-01');
            """
        )

    with TestClient(app) as client:
        response = client.get("/api/topics")
        assert response.status_code == HTTPStatus.OK
        [folder] = response.json()
        assert (folder["id"], folder["name"], folder["parent_id"]) == (7, "Existing folder", None)
        child = client.post("/api/topics", json={"name": "Child folder", "parent_id": 7})
        assert child.status_code == HTTPStatus.OK
        child_id = child.json()["id"]

    with TestClient(app) as client:
        assert [(item["id"], item["parent_id"]) for item in client.get("/api/topics").json()] == [
            (7, None), (child_id, 7)
        ]


def test_end_to_end_without_api_key_and_graph_sync(isolated_client: TestClient):
    """验证 6 Prompts + 6 Tools 架构、Zotero 文件夹管理、独立主图保存、9 大统一字段对比、选区翻译与论文移动。"""
    # 0. 校验提示词与工具严格精简为 6 个 + 6 个
    arch = isolated_client.get("/api/prompts").json()
    assert len(arch["prompts"]) == 6
    assert {p["rel_path"] for p in arch["prompts"]} == {
        "base_system_prompt.md",
        "orchestrator.md",
        "academic_translation.md",
        "paper_summary.md",
        "paper_qa.md",
        "multi_paper_analysis.md",
    }
    assert len(arch["tools"]) == 6
    assert {t["name"] for t in arch["tools"]} == {
        "search_papers",
        "get_paper_metadata",
        "get_paper_content",
        "search_paper_content",
        "get_paper_element",
        "get_paper_summary",
    }

    # 1. 创建两个领域文件夹
    f1 = isolated_client.post(
        "/api/topics",
        json={"name": "Agent Memory 领域", "research_focus": "记忆检索与更新机制", "description": "文件夹1"},
    ).json()
    f2 = isolated_client.post(
        "/api/topics",
        json={"name": "RAG 高效检索领域", "research_focus": "索引压缩", "description": "文件夹2"},
    ).json()

    # 2. 上传两篇论文到文件夹 1（同步解析）
    pdf_a = _make_sample_pdf_bytes("MemTree: Hierarchical Memory for Agents", "MemTree", "LoCoMo", "F1 and Accuracy")
    pdf_b = _make_sample_pdf_bytes("MemGraph: Fast Graph Memory", "MemGraph", "HotpotQA", "Exact Match")

    up_a = isolated_client.post(
        "/api/papers/upload",
        data={"topic_id": str(f1["id"]), "auto_parse": "true", "sync_parse": "true"},
        files={"file": ("memtree.pdf", pdf_a, "application/pdf")},
    ).json()
    assert up_a["duplicate_in_folder"] is False
    paper_a = up_a["paper"]
    paper_a_id = paper_a["id"]
    assert paper_a["parse_status"] == "completed"

    pdf_res = isolated_client.get(f"/api/papers/{paper_a_id}/pdf")
    assert pdf_res.status_code == HTTPStatus.OK
    assert pdf_res.headers["content-type"] == "application/pdf"
    assert pdf_res.headers["content-disposition"] == 'inline; filename="memtree.pdf"'
    assert pdf_res.content == pdf_a

    # 验证「论文核心主图」已单独裁剪保存且可下载
    assert paper_a["main_figure"]["has_main_figure"] is True
    mf_res = isolated_client.get(f"/api/papers/{paper_a_id}/main-figure?download=true")
    assert mf_res.status_code == 200
    assert mf_res.headers["content-type"] == "image/png"

    # 验证 9 大统一语义字段全部齐备
    expected_9_fields = {
        "research_problem",
        "motivation",
        "core_method",
        "innovation",
        "architecture",
        "dataset",
        "evaluation",
        "advantages",
        "limitations",
    }
    assert expected_9_fields.issubset(set(paper_a["structured"].keys()))

    up_b = isolated_client.post(
        "/api/papers/upload",
        data={"topic_id": str(f1["id"]), "auto_parse": "true", "sync_parse": "true"},
        files={"file": ("memgraph.pdf", pdf_b, "application/pdf")},
    ).json()
    paper_b_id = up_b["paper"]["id"]

    # 3. 验证智能阅读：论文选区翻译接口
    tr_res = isolated_client.post(
        "/api/reading/translate",
        json={
            "text": "We propose MemTree, a hierarchical memory indexing architecture.",
            "paper_id": paper_a_id,
            "page_num": 1,
        },
    ).json()
    assert "MemTree" in tr_res["translation"]

    # 4. 验证 Orchestrator + 6 Tools 溯源问答
    qa_res = isolated_client.post(
        "/api/analysis/qa",
        json={
            "topic_id": f1["id"],
            "scope_type": "single",
            "paper_ids": [paper_a_id],
            "focus_page": 1,
            "question": "What benchmark dataset and limitation are reported for MemTree?",
        },
    ).json()
    assert qa_res["coverage"]["covered_count"] == 1
    assert len(qa_res["agent_trace"]["tool_calls"]) >= 1
    assert len(qa_res["citations"]) >= 1
    assert qa_res["citations"][0]["status"] == "verified"

    # 5. 验证核心创新功能：多论文 9 大统一字段对比与实验可比性分析
    cmp_res = isolated_client.post(
        "/api/analysis/compare",
        json={"topic_id": f1["id"], "scope_type": "topic"},
    ).json()
    assert cmp_res["coverage"]["covered_count"] == 2
    assert len(cmp_res["comparison_rows"]) == 2
    assert expected_9_fields.issubset(set(cmp_res["comparison_rows"][0].keys()))
    assert cmp_res["experimental_comparability"]["is_directly_comparable"] is False

    # 6. 验证移动论文到文件夹 2，确保文件夹边界严格隔离
    mv_res = isolated_client.post(
        f"/api/papers/{paper_b_id}/move",
        json={"target_folder_id": f2["id"]},
    ).json()
    assert mv_res["moved"] is True
    f1_papers = isolated_client.get(f"/api/papers?topic_id={f1['id']}").json()
    f2_papers = isolated_client.get(f"/api/papers?topic_id={f2['id']}").json()
    assert [p["id"] for p in f1_papers] == [paper_a_id]
    assert [p["id"] for p in f2_papers] == [paper_b_id]


def test_local_sections_survive_page_breaks_and_filter_by_section_only(isolated_client: TestClient):
    with fitz.open() as doc:
        first = doc.new_page()
        first.insert_text((60, 30), "PARSER STUDY", fontsize=9)
        first.insert_text((60, 75), "Reliable Parser Study", fontsize=17)
        first.insert_text((60, 120), "Abstract", fontsize=12)
        abstract = "We propose a layout parser based on deterministic geometry."
        first.insert_text((60, 145), abstract, fontsize=10)
        first.insert_text((60, 210), "1 Introduction", fontsize=12)
        first.insert_text((60, 235), "An abstract syntax tree is unrelated to the paper summary.", fontsize=10)
        first.insert_text((60, 300), "2 Method", fontsize=12)
        first.insert_text((60, 325), "Our method orders paragraphs by their coordinates.", fontsize=10)
        first.insert_text((290, 820), "1", fontsize=10)
        second = doc.new_page()
        second.insert_text((60, 30), "PARSER STUDY", fontsize=9)
        continuation = "Continuation explains how the method handles page breaks."
        second.insert_text((60, 80), continuation, fontsize=10)
        second.insert_text((60, 180), "2.1 Geometry", fontsize=12)
        second.insert_text((60, 205), "Coordinates identify the column gutter and reading order.", fontsize=10)
        second.insert_text((60, 300), "3 Results", fontsize=12)
        second.insert_text((60, 325), "Accuracy improves on the benchmark dataset.", fontsize=10)
        second.insert_text((290, 820), "2", fontsize=10)
        pdf_bytes = doc.tobytes()

    topic = isolated_client.post("/api/topics", json={"name": "Layout regression"}).json()
    response = isolated_client.post(
        "/api/papers/upload",
        data={"topic_id": str(topic["id"]), "auto_parse": "true", "sync_parse": "true"},
        files={"file": ("layout.pdf", pdf_bytes, "application/pdf")},
    )
    assert response.status_code == HTTPStatus.OK
    paper = response.json()["paper"]
    paper_id = paper["id"]
    assert paper["parse_status"] == "completed"
    assert paper["abstract"] == abstract
    abstract_segments = get_paper_content([paper_id], paper_id, section_keyword="abstract")["segments"]
    assert len(abstract_segments) == 1
    assert abstract_segments[0]["content"] == "Abstract\n" + abstract
    method_segments = get_paper_content([paper_id], paper_id, section_keyword="method")["segments"]
    assert [segment["page"] for segment in method_segments] == [1, 2]
    assert continuation in method_segments[1]["content"]
    assert "Coordinates identify" in method_segments[1]["content"]
    assert "Accuracy improves" not in method_segments[1]["content"]
    with db_session() as conn:
        page_rows = conn.execute(
            "SELECT layout_blocks_json FROM paper_pages WHERE paper_id = ? ORDER BY page_num", (paper_id,),
        ).fetchall()
        chunk_rows = conn.execute(
            "SELECT section, content FROM paper_chunks WHERE paper_id = ?", (paper_id,),
        ).fetchall()
    blocks = [block for row in page_rows for block in json.loads(row["layout_blocks_json"])]
    assert all(block["content"] != "PARSER STUDY" for block in blocks)
    assert next(block for block in blocks if block["content"] == continuation)["section"] == "2 Method"
    assert all("An abstract syntax tree" not in row["content"] for row in chunk_rows if row["section"] == "Abstract")


def test_reparse_clears_stale_abstract_if_source_has_no_abstract(isolated_client: TestClient):
    with fitz.open() as doc:
        page = doc.new_page()
        page.insert_text((60, 65), "No Abstract Study", fontsize=17)
        page.insert_text((60, 110), "1 Introduction", fontsize=12)
        page.insert_text((60, 135), "This paper proposes an abstract syntax parser.", fontsize=10)
        pdf_bytes = doc.tobytes()
    topic = isolated_client.post("/api/topics", json={"name": "Reparse regression"}).json()
    uploaded = isolated_client.post(
        "/api/papers/upload",
        data={"topic_id": str(topic["id"]), "auto_parse": "false"},
        files={"file": ("no_abstract.pdf", pdf_bytes, "application/pdf")},
    ).json()
    paper_id = uploaded["paper"]["id"]
    with db_session() as conn:
        conn.execute("UPDATE papers SET abstract = 'Stale copyright notice', year = '2023' WHERE id = ?", (paper_id,))
    response = isolated_client.post(f"/api/papers/{paper_id}/parse?sync=true")
    assert response.status_code == HTTPStatus.OK
    assert response.json()["paper"]["abstract"] == ""
    assert response.json()["paper"]["year"] == ""
    assert isolated_client.get(f"/api/papers/{paper_id}").json()["abstract"] == ""


def test_real_paper_local_pipeline_preserves_sections_tables_and_uncertainty(isolated_client, monkeypatch):
    source = Path(__file__).resolve().parent.parent / "attention is all you need.pdf"
    monkeypatch.setattr(settings, "pdf_render_dpi", 72)
    monkeypatch.setattr(settings, "main_figure_dpi", 96)
    topic = isolated_client.post("/api/topics", json={"name": "Real PDF layout"}).json()
    response = isolated_client.post(
        "/api/papers/upload",
        data={"topic_id": str(topic["id"]), "auto_parse": "true", "sync_parse": "true"},
        files={"file": (source.name, source.read_bytes(), "application/pdf")},
    )
    assert response.status_code == HTTPStatus.OK
    paper = response.json()["paper"]
    paper_id = paper["id"]
    assert paper["parse_status"] == "completed"
    assert paper["parse_mode"] == "fallback_no_key"
    assert paper["year"] == "2017"
    assert len(paper["abstract"]) == 1139
    assert "English-to-" in paper["abstract"] and "English- to" not in paper["abstract"]
    assert paper["abstract"].startswith("The dominant sequence transduction models")
    assert "Provided proper attribution" not in paper["abstract"]
    assert "28.4 BLEU" not in paper["structured"]["research_problem"]
    assert "Transformer" in paper["structured"]["core_method"]
    assert paper["structured"]["limitations"] == "未报告"

    all_pages = get_paper_content([paper_id], paper_id)["segments"]
    assert len(all_pages) == 15
    assert len(all_pages[7]["content"]) > 2000
    architecture_pages = get_paper_content([paper_id], paper_id, section_keyword="Model Architecture")["segments"]
    fifth_page = next(segment["content"] for segment in architecture_pages if segment["page"] == 5)
    assert len(fifth_page) > 2400
    assert "3.4 Embeddings and Softmax" in fifth_page
    conclusion = get_paper_content([paper_id], paper_id, section_keyword="Conclusion")["segments"][0]["content"]
    assert "Acknowledgements" not in conclusion

    tables = get_paper_element([paper_id], paper_id, element_type="table", page_num=8)["figures_and_tables"]
    assert len(tables) == 1
    assert tables[0]["label"] == "Table 2"
    assert tables[0]["section"] == "6.1 Machine Translation"
    assert tables[0]["section_status"] == "referenced"
    assert tables[0]["extraction_status"] == "needs_review"
    assert "28.4" in str(tables[0]["rows"]) and "41.8" in str(tables[0]["rows"])
    assert any("Transformer (big)" in line and "28.4" in line and "41.8" in line for line in tables[0]["text_lines"])
    regularization = get_paper_content([paper_id], paper_id, section_keyword="5.4")["segments"]
    assert all("Table 2:" not in segment["content"] for segment in regularization)
    results = get_paper_content([paper_id], paper_id, section_keyword="6.1")["segments"]
    assert any("Table 2:" in segment["content"] for segment in results)
    assert get_paper_element([paper_id], paper_id, element_type="table", page_num=6)["figures_and_tables"][0]["section"] == "4 Why Self-Attention"
    assert get_paper_element([paper_id], paper_id, element_type="table", page_num=10)["figures_and_tables"][0]["section"] == "6.3 English Constituency Parsing"
    assert get_paper_element([paper_id], paper_id, element_type="figure", page_num=3)["figures_and_tables"][0]["section"] == "3 Model Architecture"

    formulas = get_paper_element([paper_id], paper_id, element_type="formula", page_num=4)["formulas"]
    assert len(formulas) == 1
    assert formulas[0]["latex"] == "" and formulas[0]["status"] == "needs_review"
    assert all(part in formulas[0]["raw_text"] for part in ("Attention", "softmax", "√", ")V"))
    assert len(formulas[0]["bbox"]) == 4
    figure_two = get_paper_element([paper_id], paper_id, element_type="figure", page_num=4)["figures_and_tables"][0]
    assert figure_two["section"] == "3.2 Attention"
    assert figure_two["section_status"] == "referenced_ancestor"
    assert "Scaled Dot-Product Attention" in figure_two["figure_text"][0]["content"]
    attention = get_paper_content([paper_id], paper_id, section_keyword="3.2")["segments"]
    fourth_page = next(segment["content"] for segment in attention if segment["page"] == 4)
    assert not fourth_page.startswith("Scaled Dot-Product Attention Multi-Head Attention")
    appendix = get_paper_content([paper_id], paper_id, section_keyword="Attention Visualizations")["segments"]
    assert [segment["page"] for segment in appendix] == [13, 14, 15]
    assert "registration\nAmerican" not in appendix[0]["content"]
    figure = get_paper_element([paper_id], paper_id, element_type="figure", page_num=13)["figures_and_tables"][0]
    assert figure["label"] == "Figure 3" and len(figure["rotated_text"]) > 50
    with db_session() as conn:
        rows = conn.execute(
            "SELECT section, content FROM paper_chunks WHERE paper_id = ? AND page_num = 8", (paper_id,),
        ).fetchall()
    assert all("Table 2:" not in row["content"] for row in rows if "5.4 Regularization" in row["section"])
    assert any("6.1 Machine Translation" in row["section"] and "Table 2:" in row["content"] for row in rows)


@pytest.mark.parametrize("vlm_pages", [15, 0])
def test_real_api_invocation_format_with_mocked_sdk(isolated_client: TestClient, monkeypatch, vlm_pages):
    """验证用户通过请求头 X-User-Api-Key 传入个人 Key 时，严格按 OpenAI(deepseek-v4.1-flash-1017) 与 dashscope(qwen3.7-text-embedding) 调用且不污染全局配置。"""
    captured_openai_calls = []
    captured_dashscope_calls = []
    monkeypatch.setattr(settings, "max_vlm_pages_per_paper", vlm_pages)

    class FakeCompletions:
        def create(self, **kwargs):
            captured_openai_calls.append(kwargs)
            messages = kwargs["messages"]
            user_content = messages[-1]["content"]
            if isinstance(user_content, list):
                payload = {
                    "ordered_markdown": "# Sample Title\nWe propose VLM-Parsed-Method on BenchmarkX.",
                    "blocks": [
                        {
                            "block_type": "paragraph",
                            "section": "Method",
                            "position": "左栏",
                            "content": "We propose VLM-Parsed-Method on BenchmarkX.",
                        }
                    ],
                    "figures_tables": [
                        {
                            "label": "Figure 1",
                            "kind": "main_architecture",
                            "is_main_figure_candidate": True,
                            "main_figure_score": 96,
                            "bbox_1000": [100, 80, 500, 900],
                            "position": "顶部通栏",
                            "caption": "Figure 1: Overall architecture.",
                            "summary": "Overview diagram.",
                        }
                    ],
                    "formulas": [],
                }
            else:
                payload = {
                    "metadata": {"title": "VLM Parsed Paper", "authors": "Alice", "year": "2026", "venue": "ACL", "abstract": "Summary"},
                    "fields": {
                        "research_problem": "Layout parsing",
                        "motivation": "Multi-column reading order",
                        "core_method": "VLM-Parsed-Method",
                        "innovation": "End-to-end layout grounding",
                        "architecture": "Dual-stream encoder",
                        "dataset": "BenchmarkX",
                        "evaluation": "92.5 F1",
                        "advantages": "High accuracy and fast inference",
                        "limitations": "未报告",
                    },
                    "field_evidences": {
                        "core_method": {
                            "status": "extracted",
                            "page": 1,
                            "section": "Method",
                            "quote": "We propose VLM-Parsed-Method on BenchmarkX.",
                            "element_ref": "Figure 1",
                        }
                    },
                    "summary_markdown": "Structured summary of VLM Parsed Paper.",
                }
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(payload, ensure_ascii=False)))]
            )

    class FakeOpenAI:
        def __init__(self, api_key=None, base_url=None):
            self.api_key = api_key
            self.base_url = base_url
            self.chat = SimpleNamespace(completions=FakeCompletions())

    def fake_embedding_call(model, input, api_key=None):
        captured_dashscope_calls.append({"model": model, "input": input, "api_key": api_key})
        items = [input] if isinstance(input, str) else list(input)
        return SimpleNamespace(
            status_code=HTTPStatus.OK,
            output={
                "embeddings": [
                    {"text_index": i, "embedding": [0.25, 0.5, 0.75, 0.1]} for i in range(len(items))
                ]
            },
        )

    monkeypatch.setattr("app.services.ai_client.OpenAI", FakeOpenAI)
    monkeypatch.setattr("app.services.ai_client.dashscope.TextEmbedding.call", fake_embedding_call)

    topic = isolated_client.post("/api/topics", json={"name": "BYOK 验证文件夹"}).json()
    pdf_bytes = _make_sample_pdf_bytes("VLM Parsed Paper", "VLM-Parsed-Method", "BenchmarkX", "F1")
    resp = isolated_client.post(
        "/api/papers/upload",
        headers={"X-User-Api-Key": "sk-user-own-browser-key-999"},
        data={"topic_id": str(topic["id"]), "auto_parse": "true", "sync_parse": "true"},
        files={"file": ("vlm_test.pdf", pdf_bytes, "application/pdf")},
    ).json()

    # 验证服务端全局配置依然为空（未落盘泄漏用户 Key）
    assert settings.dashscope_api_key == ""
    assert resp["paper"]["parse_mode"] == "api"
    assert resp["paper"]["structured"]["core_method"] == "VLM-Parsed-Method"
    assert resp["paper"]["structured"]["limitations"] == "未报告"
    assert resp["paper"]["main_figure"]["has_main_figure"] is True
    assert resp["paper"]["abstract"].startswith("This paper addresses the challenge")
    assert resp["paper"]["abstract"] != "Summary"

    # 验证 VLM 调用严格使用了 deepseek-v4.1-flash-1017 且包含 image_url + text
    vlm_calls = [
        call for call in captured_openai_calls
        if isinstance(call["messages"][-1]["content"], list)
    ]
    assert len(vlm_calls) == (2 if vlm_pages else 0)
    if vlm_pages:
        vlm_call = vlm_calls[0]
        assert vlm_call["model"] == "deepseek-v4.1-flash-1017"
        msg_parts = vlm_call["messages"][-1]["content"]
        assert msg_parts[0]["type"] == "image_url"
        assert msg_parts[0]["image_url"]["url"].startswith("data:image/png;base64,")
        assert msg_parts[1]["type"] == "text"

    # 验证 DashScope Embedding 严格使用了 qwen3.7-text-embedding 且携带了当前用户的 Key
    assert len(captured_dashscope_calls) >= 1
    assert captured_dashscope_calls[0]["model"] == "qwen3.7-text-embedding"
    assert captured_dashscope_calls[0]["api_key"] == "sk-user-own-browser-key-999"


def test_citation_verifier_catches_out_of_scope_and_invalid_page(isolated_client: TestClient):
    """验证证据溯源核验器能够准确拦截超出范围的论文引用、不存在的页码及弱匹配引用。"""
    t = isolated_client.post("/api/topics", json={"name": "核验测试专题"}).json()
    pdf_1 = _make_sample_pdf_bytes("Allowed Paper One", "AlphaMem", "LoCoMo", "Accuracy")
    pdf_2 = _make_sample_pdf_bytes("Out Of Scope Paper Two", "BetaMem", "SQuAD", "EM")

    p1 = isolated_client.post(
        "/api/papers/upload",
        data={"topic_id": str(t["id"]), "sync_parse": "true"},
        files={"file": ("p1.pdf", pdf_1, "application/pdf")},
    ).json()["paper"]
    p2 = isolated_client.post(
        "/api/papers/upload",
        data={"topic_id": str(t["id"]), "sync_parse": "true"},
        files={"file": ("p2.pdf", pdf_2, "application/pdf")},
    ).json()["paper"]

    report = verify_citations_and_answer(
        answer_text=f"结论测试 [P{p1['id']}-p.1]",
        raw_citations=[
            {
                "paper_id": p1["id"],
                "page": 1,
                "section": "Abstract",
                "claim": "AlphaMem 架构",
                "quote": "We propose AlphaMem, a hierarchical memory indexing architecture.",
            },
            {
                "paper_id": p2["id"],
                "page": 1,
                "section": "Abstract",
                "claim": "越界引用论文2",
                "quote": "We propose BetaMem",
            },
            {
                "paper_id": p1["id"],
                "page": 99,
                "section": "Fake",
                "claim": "越界页码",
                "quote": "non-existent page",
            },
        ],
        allowed_paper_ids=[p1["id"]],  # 仅允许 p1
    )

    statuses = [c["status"] for c in report["citations"]]
    assert statuses == ["verified", "out_of_scope", "invalid_target"]
    assert report["summary"]["verified_count"] == 1
    assert report["summary"]["out_of_scope_count"] == 1
    assert report["summary"]["invalid_count"] == 1


def test_unified_notes_crop_highlights_and_notes_rag(isolated_client: TestClient):
    """验证四种来源统一个人笔记、按专题/标题/内容检索、矩形框选裁剪、页面高亮及基于笔记的 RAG 问答。"""
    t1 = isolated_client.post("/api/topics", json={"name": "强化学习专题"}).json()
    t2 = isolated_client.post("/api/topics", json={"name": "模型压缩专题"}).json()

    pdf_grpo = _make_sample_pdf_bytes("GRPO Optimization", "GRPO", "GSM8K", "Pass@1")
    pdf_ppo = _make_sample_pdf_bytes("PPO Policy Baseline", "PPO", "GSM8K", "Pass@1")

    p_grpo = isolated_client.post(
        "/api/papers/upload",
        data={"topic_id": str(t1["id"]), "sync_parse": "true"},
        files={"file": ("grpo.pdf", pdf_grpo, "application/pdf")},
    ).json()["paper"]
    p_ppo = isolated_client.post(
        "/api/papers/upload",
        data={"topic_id": str(t1["id"]), "sync_parse": "true"},
        files={"file": ("ppo.pdf", pdf_ppo, "application/pdf")},
    ).json()["paper"]

    # 0.1 校验 PDF.js 模块在 Windows 下返回正确的 JavaScript MIME 类型
    mjs_res = isolated_client.get("/static/vendor/pdfjs/pdf.min.mjs")
    assert mjs_res.status_code == HTTPStatus.OK
    assert "javascript" in mjs_res.headers["content-type"]

    # 1. 矩形框选裁剪 PDF 区域并执行区域讲解/翻译
    crop_res = isolated_client.post(
        f"/api/papers/{p_grpo['id']}/crop",
        json={"page_num": 1, "bbox_1000": [220, 60, 520, 540]},
    )
    assert crop_res.status_code == HTTPStatus.OK
    crop_data = crop_res.json()
    assert crop_data["image_url"].startswith("/api/crops/")
    assert "GRPO" in crop_data["extracted_text"]

    img_res = isolated_client.get(crop_data["image_url"])
    assert img_res.status_code == HTTPStatus.OK
    assert img_res.headers["content-type"] == "image/png"

    explain_res = isolated_client.post(
        "/api/reading/region-action",
        json={
            "paper_id": p_grpo["id"],
            "page_num": 1,
            "bbox_1000": [220, 60, 520, 540],
            "action": "explain",
        },
    )
    assert explain_res.status_code == HTTPStatus.OK
    assert f"[P{p_grpo['id']}-p.1]" in explain_res.json()["answer_markdown"]

    # 2. PDF 页面高亮持久化与删除
    hl = isolated_client.post(
        f"/api/papers/{p_grpo['id']}/highlights",
        json={
            "page_num": 1,
            "selection_mode": "text",
            "selected_text": "We propose GRPO",
            "rects": [[0.12, 0.30, 0.36, 0.04]],
        },
    )
    assert hl.status_code == HTTPStatus.OK
    hl_id = hl.json()["id"]
    detail_with_hl = isolated_client.get(f"/api/papers/{p_grpo['id']}").json()
    assert any(item["id"] == hl_id for item in detail_with_hl["highlights"])
    assert isolated_client.delete(f"/api/highlights/{hl_id}").status_code == HTTPStatus.OK

    # 3. 四种笔记来源（manual / selection / qa / comparison）统一存储与更新
    n_manual = isolated_client.post(
        "/api/notes",
        json={
            "title": "GRPO 的核心优化机制",
            "content_markdown": "GRPO 通过组内相对奖励估计优势，减少对独立价值模型的依赖。",
            "source_type": "manual",
            "topic_id": t1["id"],
            "paper_id": p_grpo["id"],
            "page_num": 1,
            "tags": ["优势估计", "强化学习"],
        },
    ).json()
    assert n_manual["source_type"] == "manual"
    assert n_manual["page_num"] == 1

    n_sel = isolated_client.post(
        "/api/notes",
        json={
            "source_type": "selection",
            "selection_mode": "rect",
            "paper_id": p_grpo["id"],
            "page_num": 1,
            "selected_text": crop_data["extracted_text"],
            "crop_image_url": crop_data["image_url"],
            "bbox_1000": [220, 60, 520, 540],
        },
    ).json()
    assert n_sel["topic_id"] == t1["id"]
    assert n_sel["crop_image_url"] == crop_data["image_url"]
    assert crop_data["image_url"] in n_sel["content_markdown"]

    n_qa = isolated_client.post(
        "/api/notes",
        json={
            "title": "组内奖励缺乏差异的问题",
            "question": "当组内奖励一致时会有什么问题？",
            "content_markdown": "当组内采样回答奖励一致时，归一化优势可能退化为零。",
            "source_type": "qa",
            "topic_id": t1["id"],
            "paper_id": p_grpo["id"],
            "page_num": 2,
            "citations": [{"paper_id": p_grpo["id"], "page": 2, "quote": "frequent memory consolidation increases token cost"}],
        },
    ).json()

    n_cmp = isolated_client.post(
        "/api/notes",
        json={
            "title": "PPO 与 GRPO 方法对比",
            "content_markdown": "| 论文 | 方法 |\n| --- | --- |\n| PPO | 独立价值网络 |\n| GRPO | 组内相对奖励 |",
            "source_type": "comparison",
            "topic_id": t1["id"],
            "paper_ids": [p_grpo["id"], p_ppo["id"]],
        },
    ).json()
    assert len(n_cmp["linked_papers"]) == 2

    # 编辑与按专题、标题、内容、来源检索
    updated_manual = isolated_client.put(
        f"/api/notes/{n_manual['id']}",
        json={"content_markdown": "GRPO 通过组内相对奖励估计优势，无需独立 Critic 价值网络。", "tags": ["Critic-free"]},
    ).json()
    assert "Critic-free" in updated_manual["tags"]

    by_kw = isolated_client.get("/api/notes", params={"topic_id": t1["id"], "keyword": "Critic-free"}).json()
    assert [n["id"] for n in by_kw] == [n_manual["id"]]

    by_source = isolated_client.get("/api/notes", params={"source_type": "comparison"}).json()
    assert [n["id"] for n in by_source] == [n_cmp["id"]]

    by_other_topic = isolated_client.get("/api/notes", params={"topic_id": t2["id"]}).json()
    assert by_other_topic == []

    # 4. 基于个人笔记进行 RAG 问答
    notes_qa = isolated_client.post(
        "/api/notes/qa",
        json={
            "question": "GRPO 相比独立 Critic 价值网络有什么优化机制与奖励退化问题？",
            "topic_id": t1["id"],
            "include_paper_evidence": True,
        },
    )
    assert notes_qa.status_code == HTTPStatus.OK
    nqa_data = notes_qa.json()
    matched_ids = {n["id"] for n in nqa_data["matched_notes"]}
    assert n_manual["id"] in matched_ids or n_qa["id"] in matched_ids
    assert len(nqa_data["citations"]) >= 1

    # 删除单条笔记校验
    assert isolated_client.delete(f"/api/notes/{n_sel['id']}").status_code == HTTPStatus.OK
    remaining_ids = {n["id"] for n in isolated_client.get("/api/notes").json()}
    assert n_sel["id"] not in remaining_ids


def test_six_prompts_contracts_and_placeholder_rendering(isolated_client: TestClient):
    """验证优化后的 6 个提示词职责边界清晰、占位符完整替换且双语翻译/多轮上下文契约正常。"""
    from app.prompts import get_prompt_catalog, load_prompt_md

    catalog = get_prompt_catalog()
    assert len(catalog) == 6
    by_id = {item["id"]: item["content"] for item in catalog}

    # 1. base_system_prompt 仅包含通用规范，不混入具体翻译或七步讲解流程
    assert "论文原文事实" in by_id["base_system_prompt"]
    assert "模型分析推断" in by_id["base_system_prompt"]
    assert "外部背景知识" in by_id["base_system_prompt"]

    # 2. 校验各提示词在传入标准参数后无残留未替换占位符 [[...]]
    rendered_samples = [
        load_prompt_md("base_system_prompt.md"),
        load_prompt_md(
            "orchestrator.md",
            {
                "FOLDER_NAME": "强化学习",
                "SCOPE_TYPE": "topic",
                "FOCUS_CONTEXT": "paper_ids=[1], focus_page=2",
                "FOLDER_PAPERS_BRIEF": "- [P1] 《GRPO》",
                "USER_QUERY": "这篇论文的公式怎么推导？",
            },
        ),
        load_prompt_md(
            "academic_translation.md",
            {
                "PAPER_CONTEXT": "《GRPO》 第 2 页",
                "TARGET_LANG": "中英双语对照",
                "SELECTED_TEXT": "Reinforcement learning with relative rewards.",
            },
        ),
        load_prompt_md("paper_summary.md", {"PAPER_PAGES_CONTENT": "=== [Page 1] ===\nSample text."}),
        load_prompt_md(
            "paper_qa.md",
            {"USER_QUERY": "请讲解核心方法", "TOOL_EVIDENCE_CONTEXT": "[P1-p.1] Sample evidence"},
        ),
        load_prompt_md(
            "multi_paper_analysis.md",
            {
                "FOCUS_ASPECT": "方法与实验对比",
                "ALL_STRUCTURED_PAYLOAD": "[]",
                "EXTRA_CHUNKS_PAYLOAD": "无",
            },
        ),
    ]
    for text in rendered_samples:
        assert "[[" not in text and "]]" not in text

    # 3. 验证翻译接口支持 target_lang=bilingual
    tr_bi = isolated_client.post(
        "/api/reading/translate",
        json={"text": "Policy optimization in reinforcement learning.", "target_lang": "bilingual"},
    )
    assert tr_bi.status_code == HTTPStatus.OK
    assert "中英双语对照" in tr_bi.json()["translation"]


