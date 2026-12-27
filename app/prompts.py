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
        "purpose": "统一角色职责边界、三类信息来源区分、授权范围约束、引用溯源与学术表达规范",
    },
    {
        "id": "orchestrator",
        "rel_path": "orchestrator.md",
        "purpose": "多轮上下文理解、指代消解、任务承接、四类意图与范围判定、最小澄清判断及受限工具编排",
    },
    {
        "id": "academic_translation",
        "rel_path": "academic_translation.md",
        "purpose": "地道学术翻译、术语前后一致、公式与编号原样保留、双语对照及 PDF 断行残缺保守处理",
    },
    {
        "id": "paper_summary",
        "rel_path": "paper_summary.md",
        "purpose": "九大语义字段正交抽取、区分作者声明与实验验证贡献、原句证据对齐及全文/章节/选区总结",
    },
    {
        "id": "paper_qa",
        "rel_path": "paper_qa.md",
        "purpose": "事实问答、概念解释、七步方法深度拆解、公式推导、架构图与实验消融分析及多轮溯源问答",
    },
    {
        "id": "multi_paper_analysis",
        "rel_path": "multi_paper_analysis.md",
        "purpose": "复用九大字段的机制级差异对比、五维实验可比性审计、研究脉络梳理、覆盖检查与综合综述",
    },
    {
        "id": "paper_relation_typing",
        "rel_path": "paper_relation_typing.md",
        "purpose": "跨论文亲疏关系图谱单批 LLM 语义定性（4 主大类 + 9 细标签 + 有向/无向主谓判定 + 一句话理由）",
    },
]

_DEFAULT_PLACEHOLDERS: dict[str, str] = {
    "PAPER_ID": "1",
    "RECENT_HISTORY": "（当前为首轮交互，暂无历史对话）",
    "TARGET_LANG": "自动识别（英文译为规范学术中文，中文译为地道英文学术表达）",
    "SUMMARY_SCOPE": "全文入库结构化抽取与精读总结",
    "COVERAGE_MANIFEST": "已纳入当前授权范围内全部已完成解析的目标论文。",
}


def load_prompt_md(rel_path: str, replacements: dict[str, str] | None = None) -> str:
    """从 `prompts/` 目录实时读取指定 Markdown 提示词，并安全执行 `[[KEY]]` 占位符替换。"""
    target = PROMPTS_DIR / rel_path
    content = target.read_text(encoding="utf-8")
    merged = {**_DEFAULT_PLACEHOLDERS, **(replacements or {})}
    for placeholder, val in merged.items():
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

