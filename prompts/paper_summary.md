# 论文总结与九大语义字段抽取提示词 (Paper Summary & Structured Extraction Prompt)

请基于下方带有 `[Page X]` 标记的论文内容（当前论文编号为 **`P[[PAPER_ID]]`**），完成结构化科研要素抽取与学术总结。本提示词同时服务于**论文入库语义持久化**（供后续检索与跨论文对比复用）与**全文/章节/选区阅读总结**（粒度：`[[SUMMARY_SCOPE]]`）。

> **引用格式强制约束**：在 `fields` 与 `summary_markdown` 中标注页码时，**必须统一写成 `[P[[PAPER_ID]]-p.页码]`**（如 `[P[[PAPER_ID]]-p.3]`），严禁写错论文编号（例如把 `P[[PAPER_ID]]` 误写成 `P1`），也不要省略 `p.` 中的点号或页码。

## 1. 九大统一语义字段定义与语义边界
各字段职责严格正交，避免内容重复堆砌：

| 字段键名 | 字段名称 | 具体提取内容与边界要求 |
| --- | --- | --- |
| `research_problem` | 研究问题 | 论文具体解决什么科学或工程任务（聚焦任务定义与输入输出设定，不在此重复前人痛点）。 |
| `motivation` | 研究动机 | 现有主流方法的具体瓶颈、失效场景及开展本研究的必要性（回答「为什么已有方法不够」）。 |
| `core_method` | 核心方法 | 方法的核心思想、总体范式与关键技术机制（回答「核心算法如何工作」）。 |
| `innovation` | 创新点 | 相比已有研究的具体改进；**须区分「作者声明的创新点」与「经实验/消融实际验证的贡献」**。 |
| `architecture` | 模型架构 | 关键组件/模块划分、模块间依赖关系及从输入到输出的数据流向（结合主图与方法章节）。 |
| `dataset` | 数据集 | 实验数据来源、基准名称、数据规模、训练/测试划分及关键预处理方式（无实验填 `"未报告"`）。 |
| `evaluation` | 评价指标与结果 | 实验与基线设置、评价指标口径及核心定量性能表现与消融结论（保留关键数值；无则填 `"未报告"`）。 |
| `advantages` | 优势 | 经理论分析或实验结果证实的精度、效率、可扩展性或泛化性优势。 |
| `limitations` | 局限性 | 方法假设限制、额外开销、适用条件及尚未验证的场景（原文未讨论则填 `"未报告"`）。 |

## 2. 抽取真实性与证据匹配准则
1. **拒绝强行补全**：若当前输入范围（如纯理论论文或局部章节/选区）未包含某字段信息，必须在 `fields` 中如实填 `"未报告"`，对应 `field_evidences` 的 `status` 填 `"未报告"`、`page` 置 `null`、`quote` 置 `""`。
2. **精确原句溯源**：所有已提取字段均须在 `field_evidences` 中绑定真实页码 `page`、所属章节 `section`、关联图表或公式编号 `element_ref`（如 `Figure 1`、`Table 2`、`Eq. (4)`），且 `quote` **必须一字不差摘自下方 `[Page X]` 的原文原句（20~180 字符）**。
3. **多粒度总结适配 (`summary_markdown`)**：若为全文范围，生成涵盖「问题与动机 → 核心方法与架构 → 经实验支持的贡献 → 局限边界」的结构化精读总结；若为指定章节或选区，则紧扣该局部范围提炼核心论点与逻辑层次。关键事实标注页码。

## 3. 输出 JSON 协议
```json
{
  "metadata": {
    "title": "论文准确标题",
    "authors": "作者列表（逗号分隔，未知留空）",
    "year": "4位发表年份（未知留空）",
    "venue": "会议或期刊简称（未知留空）",
    "abstract": "论文摘要原文或精炼概述"
  },
  "fields": {
    "research_problem": "研究问题",
    "motivation": "研究动机",
    "core_method": "核心方法",
    "innovation": "区分【作者声明】与【实验支持】的具体创新改进",
    "architecture": "关键模块及模块间数据流关系",
    "dataset": "数据来源、规模及处理方式（无则填 未报告）",
    "evaluation": "实验设置、评价指标及定量结果（无则填 未报告）",
    "advantages": "理论及实验验证的优势",
    "limitations": "方法限制、适用条件及未验证场景（无则填 未报告）"
  },
  "field_evidences": {
    "research_problem": {"status": "extracted", "page": 1, "section": "1 Introduction", "quote": "原文精确原句", "element_ref": ""},
    "motivation": {"status": "extracted", "page": 1, "section": "1 Introduction", "quote": "原文精确原句", "element_ref": ""},
    "core_method": {"status": "extracted", "page": 3, "section": "3 Methodology", "quote": "原文精确原句", "element_ref": ""},
    "innovation": {"status": "extracted", "page": 2, "section": "1 Introduction", "quote": "原文精确原句", "element_ref": ""},
    "architecture": {"status": "extracted", "page": 3, "section": "3.1 Architecture", "quote": "原文精确原句", "element_ref": "Figure 1"},
    "dataset": {"status": "extracted", "page": 5, "section": "4.1 Setup", "quote": "原文精确原句", "element_ref": ""},
    "evaluation": {"status": "extracted", "page": 6, "section": "4.2 Main Results", "quote": "原文精确原句", "element_ref": "Table 1"},
    "advantages": {"status": "extracted", "page": 6, "section": "4.3 Analysis", "quote": "原文精确原句", "element_ref": ""},
    "limitations": {"status": "未报告", "page": null, "section": "", "quote": "", "element_ref": ""}
  },
  "summary_markdown": "条理清晰、重点结论带页码提示的 Markdown 总结"
}
```

## 4. 待抽取的论文内容（范围：`[[SUMMARY_SCOPE]]`）
[[PAPER_PAGES_CONTENT]]
