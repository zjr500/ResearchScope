from http import HTTPStatus
from types import SimpleNamespace
import json
import pymupdf as fitz
import pytest
from fastapi.testclient import TestClient

from app.config import settings
from app.database import db_session, init_db
from app.main import app
from app.services.verifier import verify_citations_and_answer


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


def test_real_api_invocation_format_with_mocked_sdk(isolated_client: TestClient, monkeypatch):
    """验证用户通过请求头 X-User-Api-Key 传入个人 Key 时，严格按 OpenAI(deepseek-v4.1-flash-1017) 与 dashscope(qwen3.7-text-embedding) 调用且不污染全局配置。"""
    captured_openai_calls = []
    captured_dashscope_calls = []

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

    # 验证 VLM 调用严格使用了 deepseek-v4.1-flash-1017 且包含 image_url + text
    vlm_call = captured_openai_calls[0]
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
