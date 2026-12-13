"""
Agent 标准受限工具包（严格限定为 6 个只读分析工具，文件夹与论文增删移动使用普通后端 API）：
1. search_papers
2. get_paper_metadata
3. get_paper_content
4. search_paper_content
5. get_paper_element
6. get_paper_summary
"""

from typing import Any

from tools.get_paper_content import get_paper_content
from tools.get_paper_element import get_paper_element
from tools.get_paper_metadata import get_paper_metadata
from tools.get_paper_summary import get_paper_summary
from tools.search_paper_content import search_paper_content
from tools.search_papers import search_papers

TOOL_SPEC_LIST = [
    {"name": "search_papers", "description": "检索当前文件夹内的论文列表及核心方法概览"},
    {"name": "get_paper_metadata", "description": "获取论文基本信息（标题、作者、年份、会议、独立主图信息）"},
    {"name": "get_paper_content", "description": "获取论文全文核心内容、指定页码或指定章节原文"},
    {"name": "search_paper_content", "description": "在当前文件夹论文内语义混合检索原文片段"},
    {"name": "get_paper_element", "description": "获取指定论文的公式（LaTeX）、核心主图/图片或实验表格"},
    {"name": "get_paper_summary", "description": "获取已生成并缓存的 9 大统一语义字段与结构化论文摘要"},
]


def execute_tool_call(
    tool_name: str,
    args: dict[str, Any],
    folder_id: int | None,
    allowed_paper_ids: list[int],
) -> Any:
    """在当前文件夹边界内安全执行 6 个标准 Agent 工具之一。"""
    default_pid = allowed_paper_ids[0] if allowed_paper_ids else -1

    if tool_name == "search_papers":
        return search_papers(
            folder_id=folder_id,
            allowed_paper_ids=allowed_paper_ids,
            keyword=str(args.get("keyword") or ""),
        )
    if tool_name == "get_paper_metadata":
        pids = args.get("paper_ids")
        return get_paper_metadata(
            allowed_paper_ids=allowed_paper_ids,
            paper_ids=pids if isinstance(pids, list) else None,
        )
    if tool_name == "get_paper_content":
        pid = int(args.get("paper_id") or default_pid)
        pno = args.get("page_num")
        return get_paper_content(
            allowed_paper_ids=allowed_paper_ids,
            paper_id=pid,
            section_keyword=args.get("section_keyword"),
            page_num=int(pno) if isinstance(pno, int) or str(pno or "").isdigit() else None,
        )
    if tool_name == "search_paper_content":
        pids = args.get("paper_ids")
        return search_paper_content(
            allowed_paper_ids=allowed_paper_ids,
            query=str(args.get("query") or ""),
            paper_ids=pids if isinstance(pids, list) else None,
            top_k=int(args.get("top_k") or 6),
        )
    if tool_name == "get_paper_element":
        pid = int(args.get("paper_id") or default_pid)
        pno = args.get("page_num")
        return get_paper_element(
            allowed_paper_ids=allowed_paper_ids,
            paper_id=pid,
            element_type=str(args.get("element_type") or "all"),
            page_num=int(pno) if isinstance(pno, int) or str(pno or "").isdigit() else None,
        )
    if tool_name == "get_paper_summary":
        pids = args.get("paper_ids")
        return get_paper_summary(
            allowed_paper_ids=allowed_paper_ids,
            paper_ids=pids if isinstance(pids, list) else None,
        )
    raise ValueError(f"未知的 Agent 工具: {tool_name}")
