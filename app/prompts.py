"""
统一提示词加载引擎（严格对应 `prompts/` 目录下的 6 个核心 Markdown 提示词文件）。
"""

from pathlib import Path
from typing import Any

PROMPTS_DIR = Path(__file__).resolve().parent.parent / "prompts"

PROMPT_SPECS: list[dict[str, str]] = [
    {
        "id": "base_system_prompt",
        "rel_path": "base_system_prompt.md",
        "purpose": "公共角色、学术准确性、文件夹来源约束",
    },
    {
        "id": "orchestrator",
        "rel_path": "orchestrator.md",
        "purpose": "上下文理解、意图识别、从 6 个标准工具中动态选择工具",
    },
    {
        "id": "academic_translation",
        "rel_path": "academic_translation.md",
        "purpose": "论文选区学术文本精准翻译与专业术语释义",
    },
    {
        "id": "paper_summary",
        "rel_path": "paper_summary.md",
        "purpose": "论文 9 大统一语义字段与原文证据链抽取及结构化总结",
    },
    {
        "id": "paper_qa",
        "rel_path": "paper_qa.md",
        "purpose": "论文问答、方法讲解、公式推导、图表理解与溯源回答",
    },
    {
        "id": "multi_paper_analysis",
        "rel_path": "multi_paper_analysis.md",
        "purpose": "跨论文 9 大统一字段对比、实验可比性分析与研究脉络梳理",
    },
]


def load_prompt_md(rel_path: str, replacements: dict[str, str] | None = None) -> str:
    """从 `prompts/` 目录实时读取指定 Markdown 提示词，并安全执行 `[[KEY]]` 占位符替换。"""
    target = PROMPTS_DIR / rel_path
    content = target.read_text(encoding="utf-8")
    if replacements:
        for placeholder, val in replacements.items():
            token = placeholder if placeholder.startswith("[[") else f"[[{placeholder}]]"
            content = content.replace(token, str(val))
    return content


def build_system_prompt(role_addon: str = "") -> str:
    """加载 `base_system_prompt.md` 作为公共学术规范底座，并拼接当前阶段的特定职责声明。"""
    base = load_prompt_md("base_system_prompt.md")
    if role_addon.strip():
        return f"{base}\n\n## 当前阶段角色职责\n{role_addon.strip()}"
    return base


def get_prompt_catalog() -> list[dict[str, Any]]:
    """返回全部 12 个分层提示词的元信息与实时 Markdown 内容（供接口与前端审阅）。"""
    catalog: list[dict[str, Any]] = []
    for spec in PROMPT_SPECS:
        md_text = load_prompt_md(spec["rel_path"])
        catalog.append(
            {
                **spec,
                "content": md_text,
            }
        )
    return catalog

