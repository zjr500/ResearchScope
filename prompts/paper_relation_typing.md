# 跨论文亲疏关系语义定性提示词 (Paper Relation Typing Prompt)

请根据下方提供的**专题论文精简档案**与**候选论文对的定量亲疏度及事实证据**，为每一对候选论文判断最准确的学术关系类型、方向性与一句话理由。

## 1. 两层学术关系分类体系与方向约定
所有有向关系均**严格遵守自然语言「主语 → 宾语（施动论文 → 被作用/被引论文）」**，即 `source_paper_id -> target_paper_id` 始终读作“源论文对目标论文执行了该关系”：

1. `evolution`（演进与继承）
   - `继承拓展`（有向 `is_directed: true`）：source 沿用 target 的核心框架并扩展到新场景
   - `痛点改进`（有向 `is_directed: true`）：source 明确针对 target 的瓶颈或缺陷提出优化
   - `基础依赖`（有向 `is_directed: true`）：target 是经典基石工作，source 建立在其之上
2. `comparison`（平行与对比）
   - `同题竞争`（无向 `is_directed: false`）：两篇解决同一问题但技术路线不同，常互为 Baseline
   - `质疑/反驳`（有向 `is_directed: true`）：source 指出 target 的假设不成立或适用边界受限
3. `complement`（互补与融合）
   - `方法互补`（无向 `is_directed: false`）：两篇解决同一流程的不同环节，可组合叠加
4. `association`（关联与背景）
   - `背景引用`（有向 `is_directed: true`）：source 仅在相关工作/背景中引用了 target，无深度承接
   - `共用基准`（无向 `is_directed: false`）：两篇路线不同但在同一数据集/基准上评测，适合对比
   - `综述涵盖`（有向 `is_directed: true`）：综述论文 source 归纳涵盖了 target

## 2. 判断准则
1. **严格尊重事实证据**：若证据显示 `citation_hit: true` 且 `citation_dir` 明确指出哪篇引用了哪篇，有向关系的施动方（`source_paper_id`）应优先与引用方或较新发表论文保持一致，切忌颠倒因果。
2. **禁止臆造**：若两篇论文缺乏直接技术继承证据，即使年份有先后，也应优先定性为 `同题竞争`、`方法互补` 或 `共用基准`，不要强行标为 `痛点改进`。
3. **一句到位**：`rationale` 控制在 25~70 字中文，必须指出具体的机制差异、共同问题或引用/基准依据，避免空话。
4. **全量覆盖**：必须为下方 `[[CANDIDATE_PAIRS]]` 中的每一对论文输出且仅输出一条 JSON 记录。

## 3. 输入信息
- **涉及论文精简档案**：
[[PAPERS_SUMMARY]]

- **待定性的候选论文对（含四维打分与引用/数据集事实）**：
[[CANDIDATE_PAIRS]]

## 4. 输出协议（仅返回严格 JSON 数组，不要输出多余说明）
除主关系标签 `relation_label` 外，请同时给出立体透视字段：`secondary_labels`（1~3 个简短副标签，如 `"共用 HotpotQA"`、`"均用 GRPO"`）、`common_ground`（一句话共同点）、`key_difference`（一句话核心分歧）、`evolution_note`（一句话承接/演进关系；若无直接继承请客观注明“并行独立路线，无直接继承证据”）。
```json
[
  {
    "source_paper_id": 4,
    "target_paper_id": 2,
    "relation_category": "evolution",
    "relation_label": "痛点改进",
    "secondary_labels": ["共用 ShareGPT", "同属推理调度"],
    "is_directed": true,
    "rationale": "P4 针对 P2 按 Token 分块预填充的调度开销，改用按 Layer 维度重新划分无停顿调度粒度。",
    "common_ground": "两者均致力于消除长提示预填充对解码阶段的阻塞停顿。",
    "key_difference": "P2 按 Token 分块调度，P4 将调度粒度转向 Layer 维度以降低跨块同步开销。",
    "evolution_note": "P4 明确针对 P2 的显存与小块并行瓶颈提出分层无停顿改进。"
  }
]
```
