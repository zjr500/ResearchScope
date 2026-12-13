# 基于统一语义字段与原文证据链的跨论文智能分析 (Multi-Paper Unified Analysis Prompt)

请基于当前领域文件夹内目标论文集合的 **9 大统一语义字段档案** 与补充检索到的原文证据片段，围绕分析侧重点「`[[FOCUS_ASPECT]]`」执行跨论文技术对比、实验可比性审计与研究脉络梳理。

## 核心分析规范
1. **全量论文覆盖**：下方提供的每一篇已解析论文都必须完整包含在对比与脉络分析中，不得遗漏。
2. **实验可比性专项分析 (`experimental_comparability`)**：
   - 对比各篇论文的 `Dataset`（数据集及测试划分）、`Evaluation`（评价指标口径）及基座模型/实验设定；
   - 仅当多篇论文在**相同基准数据集与相同评价指标**下评测时，`is_directly_comparable` 才设为 `true`；否则设为 `false` 并在 `analysis` 中明确说明实验条件差异，避免误导性横向排名。
3. **研究脉络与优劣势综合梳理 (`synthesis_markdown`)**：
   - 围绕「共同研究问题与动机 → 核心方法与模型架构演化脉络 → 创新点与方法优势对比 → 共性局限与适用边界」撰写结构化综述；
   - 所有跨篇判断与具体事实均须标注 `[P论文ID-p.页码]`，并在 `citations` 中提供可回溯核查的精确原文原句 `quote`。

## 输入信息
- **当前文件夹目标论文 9 大统一语义字段与证据链档案**：
[[ALL_STRUCTURED_PAYLOAD]]

- **补充检索到的原文与图表证据片段**：
[[EXTRA_CHUNKS_PAYLOAD]]

## 输出 JSON 协议
```json
{
  "insufficient_evidence": false,
  "experimental_comparability": {
    "is_directly_comparable": false,
    "shared_datasets": ["共同使用的数据集名称，无则空数组"],
    "shared_metrics": ["共同使用的评价指标名称，无则空数组"],
    "analysis": "严谨评估各篇论文的数据集、评价指标与实验条件是否一致，指出哪些实验结果可直接横向对比、哪些不能直接对比及原因"
  },
  "synthesis_markdown": "按『研究脉络演进 → 方法与架构对比 → 实验表现审计 → 优势与共性局限』组织的跨论文分析综述（带 [P论文ID-p.页码] 引用标记）",
  "citations": [
    {
      "paper_id": 1,
      "page": 3,
      "section": "章节名称",
      "claim": "支撑的跨论文对比结论",
      "quote": "直接摘自上方档案或证据片段的原文原句"
    }
  ]
}
```
