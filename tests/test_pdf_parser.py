import re

import pymupdf as fitz
import pytest

from app.services.pdf_parser import (
    _annotate_section_paths,
    _associate_local_figures_and_tables,
    _build_chunks_from_pages,
    _extract_ordered_blocks_pymupdf,
    _heuristic_structured_extract,
)


def _pages_data(page):
    markdown, blocks, _, _ = _extract_ordered_blocks_pymupdf(page)
    return [{"page_num": 1, "ordered_markdown": markdown, "blocks": blocks}]


def test_single_column_abstract_is_complete_and_excludes_front_matter_and_footnotes():
    first = (
        "Sequence models traditionally rely on recurrent encoders and decoders. "
        "We propose a new architecture based entirely on attention mechanisms. "
        "Experiments on translation tasks demonstrate improved quality and parallelism. "
        "Our model generalizes to parsing with both large and limited training data. "
    ) * 2
    second = "We achieve BLEU = 28.4 on the translation benchmark."
    with fitz.open() as doc:
        page = doc.new_page(width=612, height=792)
        page.insert_text((130, 45), "Permission notice: this paper may be reproduced.", fontsize=10)
        page.insert_text((140, 95), "Attention Study", fontsize=17)
        page.insert_text((280, 155), "Abstract", fontsize=12)
        assert page.insert_textbox(fitz.Rect(140, 175, 480, 330), first, fontsize=10) >= 0
        page.insert_text((140, 355), second, fontsize=10)
        page.insert_text((140, 400), "Keywords", fontsize=12)
        page.insert_text((140, 420), "attention; translation", fontsize=10)
        page.insert_text((60, 480), "1.", fontsize=12)
        page.insert_text((90, 480), "Introduction", fontsize=12)
        page.insert_text((60, 505), "An abstract representation is not the paper abstract.", fontsize=10)
        page.insert_text((60, 640), "* Equal contribution. This is not abstract content.", fontsize=8)
        pages = _pages_data(page)

    metadata = _heuristic_structured_extract("fallback", pages)["metadata"]
    assert metadata["title"] == "Attention Study"
    assert metadata["abstract"] == re.sub(r"\s+", " ", first).strip() + "\n\n" + second
    assert len(metadata["abstract"]) > 600
    blocks = pages[0]["blocks"]
    assert any(b["block_type"] == "heading" and b["content"] == "1. Introduction" for b in blocks)
    assert next(b for b in blocks if b["content"].startswith("* Equal"))["block_type"] == "footnote"


def test_two_columns_are_ordered_within_full_width_bands():
    with fitz.open() as doc:
        page = doc.new_page(width=600, height=800)
        for x, number, name, y in (
            (50, 1, "Introduction", 85),
            (320, 2, "Related Work", 85),
            (50, 4, "Experiments", 455),
            (320, 5, "Limitations", 455),
        ):
            page.insert_text((x, y), f"{number} {name}", fontsize=12)
            text = f"Section {number} discusses its own evidence and observations. " * 3
            assert page.insert_textbox(fitz.Rect(x, y + 15, x + 230, y + 120), text, fontsize=10) >= 0
        page.insert_text((240, 300), "3 Shared Analysis", fontsize=12)
        spanning = "This full width paragraph separates the upper columns from the lower columns. " * 2
        assert page.insert_textbox(fitz.Rect(50, 320, 550, 385), spanning, fontsize=10) >= 0
        pages = _pages_data(page)

    blocks = pages[0]["blocks"]
    assert [b["content"] for b in blocks if b["block_type"] == "heading"] == [
        "1 Introduction", "2 Related Work", "3 Shared Analysis", "4 Experiments", "5 Limitations",
    ]
    for number in (1, 2, 4, 5):
        body = next(b for b in blocks if b["content"].startswith(f"Section {number} discusses"))
        assert body["section"].startswith(str(number))
        assert body["position"] == ("左栏" if number in (1, 4) else "右栏")
        assert len(body["bbox"]) == 4
    assert next(b for b in blocks if b["content"].startswith("This full width"))["section"] == "3 Shared Analysis"


def test_unnumbered_appendix_heading_ends_reference_section():
    with fitz.open() as doc:
        doc.new_page()
        page = doc.new_page()
        page.insert_text((60, 75), "Attention Visualizations", fontname="hebo", fontsize=12)
        page.insert_text((60, 110), "This appendix explains the attention patterns learned by the model.", fontsize=10)
        page.insert_text((60, 140), "The observations complement the results reported in the main text.", fontsize=10)
        _, blocks, _, _ = _extract_ordered_blocks_pymupdf(page, initial_section="References")
    assert blocks[0]["block_type"] == "heading"
    assert blocks[0]["section"] == "Attention Visualizations"
    assert all(block["section"] == "Attention Visualizations" for block in blocks)


@pytest.mark.parametrize(
    ("text", "font", "expected"),
    [
        ("Abstract: We propose a deterministic parser for scientific documents.", "helv",
         "We propose a deterministic parser for scientific documents."),
        ("Abstract- We recover the reading order without a vision model.", "helv",
         "We recover the reading order without a vision model."),
        ("摘要：本文提出基于文字坐标的论文版面分析方法。", "china-s",
         "本文提出基于文字坐标的论文版面分析方法。"),
    ],
)
def test_inline_abstract_preserves_body(text, font, expected):
    with fitz.open() as doc:
        page = doc.new_page()
        page.insert_text((60, 100), text, fontname=font, fontsize=10)
        page.insert_text((60, 160), "1 Introduction", fontsize=12)
        page.insert_text((60, 190), "This paper discusses abstract syntax in the introduction.", fontsize=10)
        pages = _pages_data(page)
    assert _heuristic_structured_extract("fallback", pages)["metadata"]["abstract"] == expected


@pytest.mark.parametrize("keyword_line", ["Keywords: geometry, parsing", "Index Terms- geometry, parsing"])
def test_abstract_stops_at_inline_keywords_in_the_same_pdf_block(keyword_line):
    with fitz.open() as doc:
        page = doc.new_page()
        text = f"Abstract\nWe propose a geometry parser.\n{keyword_line}\n1 Introduction\nBackground material."
        assert page.insert_textbox(fitz.Rect(60, 100, 500, 300), text, fontsize=10) >= 0
        pages = _pages_data(page)
    assert _heuristic_structured_extract("fallback", pages)["metadata"]["abstract"] == "We propose a geometry parser."


def test_chunks_keep_section_boundaries_and_parent_sections():
    pages = [{
        "page_num": 1,
        "blocks": [
            {"block_type": "heading", "section": "Abstract", "content": "Abstract"},
            {"block_type": "paragraph", "section": "Abstract", "content": "The actual abstract."},
            {"block_type": "heading", "section": "1 Method", "content": "1 Method"},
            {"block_type": "paragraph", "section": "1 Method", "content": "The method overview."},
            {"block_type": "heading", "section": "1.1 Geometry", "content": "1.1 Geometry"},
            {"block_type": "paragraph", "section": "1.1 Geometry", "content": "The geometry details."},
            {"block_type": "heading", "section": "2 Results", "content": "2 Results"},
            {"block_type": "paragraph", "section": "2 Results", "content": "The measured results."},
        ],
    }]
    _annotate_section_paths(pages)
    chunks = _build_chunks_from_pages(pages, max_chars=5000)
    assert [(chunk["section"], chunk["content"]) for chunk in chunks] == [
        ("Abstract", "Abstract\nThe actual abstract."),
        ("1 Method", "1 Method\nThe method overview."),
        ("1 Method > 1.1 Geometry", "1.1 Geometry\nThe geometry details."),
        ("2 Results", "2 Results\nThe measured results."),
    ]


def test_floating_table_without_local_reference_does_not_inherit_previous_section():
    pages = [
        {"page_num": 1, "blocks": [
            {"block_type": "heading", "section": "1 Previous", "content": "1 Previous"},
            {"block_type": "table", "section": "图表（章节待确认）", "nearby_section": "1 Previous",
             "element_label": "Table 2", "content": "Table 2: Results."},
        ], "figures_tables": [{"label": "Table 2", "kind": "table"}]},
        {"page_num": 2, "blocks": [
            {"block_type": "heading", "section": "2 Discussion", "content": "2 Discussion"},
            {"block_type": "paragraph", "section": "2 Discussion", "content": "Table 2 summarizes the results."},
        ], "figures_tables": []},
    ]
    _annotate_section_paths(pages)
    _associate_local_figures_and_tables(pages)
    table = pages[0]["blocks"][1]
    assert table["section"] == "图表（章节待确认）"
    assert pages[0]["figures_tables"][0]["section_status"] == "uncertain"


def test_field_evidence_prefers_matching_section_and_does_not_invent_missing_fields():
    pages = [{
        "page_num": 1,
        "ordered_markdown": "",
        "blocks": [
            {"block_type": "paragraph", "section": "Abstract",
             "content": "This paper presents a novel algorithm. A general overview follows."},
            {"block_type": "paragraph", "section": "2 Method",
             "content": "Here is background context. We propose AccurateParser, a method based on geometry."},
            {"block_type": "paragraph", "section": "3 Conclusion",
             "content": "Previous systems had high training cost. Our system performs well."},
            {"block_type": "paragraph", "section": "References",
             "content": "Prior Author. A limitation of previous parsers. 2020."},
        ],
    }]
    result = _heuristic_structured_extract("fallback", pages)
    assert result["fields"]["core_method"] == "We propose AccurateParser, a method based on geometry."
    assert result["field_evidences"]["core_method"]["section"] == "2 Method"
    assert result["fields"]["limitations"] == "未报告"
    assert result["field_evidences"]["limitations"]["page"] is None


def test_missing_abstract_does_not_use_title_or_keyword_hit():
    with fitz.open() as doc:
        page = doc.new_page()
        page.insert_text((60, 65), "Parser Study", fontsize=17)
        page.insert_text((60, 120), "1 Introduction", fontsize=12)
        page.insert_text((60, 145), "This paper proposes an abstract syntax parser.", fontsize=10)
        pages = _pages_data(page)
    assert _heuristic_structured_extract("fallback", pages)["metadata"]["abstract"] == ""


def test_heuristics_do_not_report_benchmark_year_or_results_as_problem():
    pages = [{
        "page_num": 1,
        "ordered_markdown": "",
        "blocks": [
            {"block_type": "paragraph", "section": "Abstract",
             "content": "Our model achieves 28.4 BLEU on the WMT 2014 translation task."},
            {"block_type": "paragraph", "section": "1 Introduction",
             "content": "Sequence modeling and transduction problems include machine translation."},
            {"block_type": "paragraph", "section": "4 Discussion",
             "content": "We plan to investigate this approach further in future work."},
        ],
    }]
    result = _heuristic_structured_extract("fallback", pages)
    assert result["metadata"]["year"] == ""
    assert result["fields"]["research_problem"] == pages[0]["blocks"][1]["content"]
    assert result["fields"]["limitations"] == "未报告"


def test_separate_formula_fragments_are_not_presented_as_complete_latex():
    with fitz.open() as doc:
        page = doc.new_page()
        page.insert_text((60, 100), "1 Method", fontsize=12)
        page.insert_text((200, 150), "score = numerator", fontsize=10)
        page.insert_text((260, 160), "denominator", fontsize=10)
        page.insert_text((200, 190), "other = value", fontsize=10)
        markdown, blocks, _, formulas = _extract_ordered_blocks_pymupdf(page)
    assert len(formulas) == 2
    assert all(f["latex"] == "" and f["status"] == "needs_review" for f in formulas)
    assert "numerator" in formulas[0]["raw_text"]
    assert "denominator" in formulas[0]["raw_text"]
    assert "other" not in formulas[0]["raw_text"]
    assert formulas[0]["section"] == "1 Method"
    assert all("须核对原页" in b["content"] for b in blocks if b["block_type"] == "formula")
    assert "$$" not in markdown


def test_multiline_title_authors_year_and_dehyphenation():
    with fitz.open() as doc:
        page = doc.new_page(width=612, height=792)
        page.insert_text((60, 40), "July 2-7, 2026 ©2026 Association for Computational Linguistics", fontsize=8)
        page.insert_text((60, 80), "Agentic Memory: Learning Unified Long-Term", fontsize=15)
        page.insert_text((60, 100), "and Short-Term Memory Management", fontsize=15)
        page.insert_text((60, 130), "Alice Smith1, Bob Chen2", fontsize=10)
        page.insert_text((60, 148), "1Example University", fontsize=9)
        page.insert_text((60, 180), "Abstract", fontname="hebo", fontsize=12)
        page.insert_textbox(
            fitz.Rect(60, 198, 520, 310),
            "Agents face fun-\ndamental challenges in long-\nterm reasoning with finite context.",
            fontsize=10,
        )
        pages = _pages_data(page)

    meta = _heuristic_structured_extract("fallback", pages)["metadata"]
    assert meta["title"] == "Agentic Memory: Learning Unified Long-Term and Short-Term Memory Management"
    assert "Alice Smith" in meta["authors"] and "Bob Chen" in meta["authors"]
    assert meta["year"] == "2026"
    assert "fundamental" in meta["abstract"]
    assert "long-term" in meta["abstract"]


def test_copyright_footer_is_excluded_from_abstract():
    with fitz.open() as doc:
        page = doc.new_page(width=612, height=792)
        page.insert_text((60, 80), "Prompt Optimization Study", fontsize=16)
        page.insert_text((60, 130), "Abstract", fontname="hebo", fontsize=12)
        page.insert_textbox(
            fitz.Rect(60, 150, 290, 260),
            "We propose a trajectory-based credit assignment method for multi-agent systems.",
            fontsize=10,
        )
        page.insert_textbox(
            fitz.Rect(60, 700, 290, 760),
            "Proceedings of the 43rd International Conference on Machine Learning. PMLR 306, 2026. Copyright 2026 by the author(s).",
            fontsize=8,
        )
        pages = _pages_data(page)

    meta = _heuristic_structured_extract("fallback", pages)["metadata"]
    assert "PMLR 306" not in meta["abstract"]
    assert "Copyright 2026" not in meta["abstract"]
    assert meta["year"] == "2026"


def test_fake_headings_in_numbered_lists_and_plain_method_word_are_ignored():
    with fitz.open() as doc:
        page = doc.new_page(width=612, height=792)
        page.insert_text((60, 80), "1 Introduction", fontname="hebo", fontsize=12)
        page.insert_text((60, 110), "Method", fontsize=9)
        page.insert_text((60, 135), "1. Read the provided conversation rounds", fontsize=10)
        page.insert_text((60, 155), "4. Do NOT include greetings, filler text, or", fontsize=10)
        page.insert_text((60, 185), "This paragraph belongs to the introduction section.", fontsize=10)
        _, blocks, _, _ = _extract_ordered_blocks_pymupdf(page)

    headings = [b["content"] for b in blocks if b["block_type"] == "heading"]
    assert headings == ["1 Introduction"]
    body = next(b for b in blocks if "belongs to the introduction" in b["content"])
    assert body["section"] == "1 Introduction"


def test_formula_filter_excludes_legend_fragments_and_pseudocode():
    with fitz.open() as doc:
        page = doc.new_page()
        page.insert_text((60, 90), "3 Method", fontname="hebo", fontsize=12)
        page.insert_text((200, 130), "K=3", fontsize=10)
        page.insert_text((200, 155), "3: for t = 0, 1, ..., T do", fontsize=10)
        page.insert_text((200, 190), "loss = alpha * mse + beta", fontsize=10)
        _, _, _, formulas = _extract_ordered_blocks_pymupdf(page)

    assert len(formulas) == 1
    assert "loss = alpha * mse + beta" in formulas[0]["raw_text"]
    assert formulas[0]["section"] == "3 Method"


def test_dedicated_limitations_section_and_prior_work_exclusion():
    pages_with_limit = [{
        "page_num": 1,
        "ordered_markdown": "",
        "blocks": [
            {"block_type": "paragraph", "section": "Abstract",
             "content": "Existing agents face fundamental limitations in long-horizon reasoning. To address these limitations, we propose DemoMem."},
            {"block_type": "paragraph", "section": "Limitations",
             "content": "Our current RL policy requires extra rollouts during offline training and remains sensitive to reward design."},
        ],
    }]
    res_with = _heuristic_structured_extract("Demo", pages_with_limit)
    assert "extra rollouts" in res_with["fields"]["limitations"]
    assert res_with["field_evidences"]["limitations"]["section"] == "Limitations"

    pages_without_limit = [{
        "page_num": 1,
        "ordered_markdown": "",
        "blocks": [
            {"block_type": "paragraph", "section": "1 Introduction",
             "content": "To address these limitations, we propose DemoMem for efficient memory compression."},
            {"block_type": "paragraph", "section": "5 Conclusion",
             "content": "Our experiments confirm strong efficiency across all tested benchmarks."},
        ],
    }]
    res_without = _heuristic_structured_extract("Demo", pages_without_limit)
    assert res_without["fields"]["limitations"] == "未报告"
