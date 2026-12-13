# 论文统一语义字段抽取与结构化总结 (Paper Summary & Unified Extraction Prompt)

请基于下方带有 `[Page X]` 页码标记的论文解析内容（含正文、公式与主图/图表信息），抽取**跨论文智能分析所需的 9 大统一语义字段与原文证据链**，并生成一份精炼的结构化论文精读总结。

## 9 大统一语义字段规范
1. `research_problem`（Research Problem | 研究问题）：论文试图解决的具体科学或工程问题。
2. `motivation`（Motivation | 研究动机）：现有方法存在的痛点、瓶颈与本文切入动机。
3. `core_method`（Core Method | 核心方法）：本文提出的核心方法思想与算法机制。
4. `innovation`（Innovation | 创新点）：相较已有工作的核心创新贡献（分点简述）。
5. `architecture`（Architecture | 模型架构）：整体系统/模型架构组成、模块划分与数据流（结合论文主图描述）。
6. `dataset`（Dataset | 数据集）：实验评测所采用的数据集或 Benchmark（无实验则填 `"未报告"`）。
7. `evaluation`（Evaluation | 评价指标及实验结果）：评价指标、对比基线及核心定量实验提升结果（无实验则填 `"未报告"`）。
8. `advantages`（Advantages | 方法优势）：在性能、效率、泛化性或可解释性上的显著优势。
9. `limitations`（Limitations | 局限性）：作者讨论的局限性、计算开销代价或适用边界（原文未讨论则填 `"未报告"`）。

## 证据链防幻觉约束
- 若原文未包含某字段信息，如实填写 `"未报告"` 或 `"未提取"`，严禁利用外部知识编造数值或数据集。
- `field_evidences` 中的 `quote` 必须**一字不差直接摘自下方 `[Page X]` 原文原句（20~180 字）**，不得用摘要替代原文，确保用户可回跳原页核对。

## 输出 JSON 协议
```json
{
  "metadata": {
    "title": "论文准确标题",
    "authors": "作者列表（逗号分隔，未知留空）",
    "year": "发表年份（4位数字，未知留空）",
    "venue": "发表会议或期刊简称（未知留空）",
    "abstract": "摘要概括或原文"
  },
  "fields": {
    "research_problem": "研究问题",
    "motivation": "研究动机",
    "core_method": "核心方法",
    "innovation": "创新点",
    "architecture": "模型架构",
    "dataset": "数据集（无则填 未报告）",
    "evaluation": "评价指标及实验结果（无则填 未报告）",
    "advantages": "方法优势",
    "limitations": "局限性（未提及则填 未报告）"
  },
  "field_evidences": {
    "research_problem": {"status": "extracted", "page": 1, "section": "1 Introduction", "quote": "摘自原文的精确原句", "element_ref": ""},
    "motivation": {"status": "extracted", "page": 1, "section": "1 Introduction", "quote": "摘自原文的精确原句", "element_ref": ""},
    "core_method": {"status": "extracted", "page": 3, "section": "3 Method", "quote": "摘自原文的精确原句", "element_ref": ""},
    "innovation": {"status": "extracted", "page": 2, "section": "1 Introduction", "quote": "摘自原文的精确原句", "element_ref": ""},
    "architecture": {"status": "extracted", "page": 3, "section": "3.1 Architecture", "quote": "摘自原文的精确原句", "element_ref": "Figure 1"},
    "dataset": {"status": "extracted", "page": 5, "section": "4 Experiments", "quote": "摘自原文的精确原句", "element_ref": "Table 1"},
    "evaluation": {"status": "extracted", "page": 6, "section": "4.2 Main Results", "quote": "摘自原文的精确原句", "element_ref": "Table 2"},
    "advantages": {"status": "extracted", "page": 6, "section": "4.3 Analysis", "quote": "摘自原文的精确原句", "element_ref": ""},
    "limitations": {"status": "未报告", "page": null, "section": "", "quote": "", "element_ref": ""}
  },
  "summary_markdown": "条理清晰的论文结构化精读总结（涵盖核心定位、方法架构、关键实验表现与局限，关键结论带页码提示）"
}
```

## 论文逐页版面与图表输入内容：
[[PAPER_PAGES_CONTENT]]
