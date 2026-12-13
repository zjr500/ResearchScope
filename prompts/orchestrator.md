只输出检索计划 JSON。先锁定请求点名的论文，禁止添加其他论文或猜测页码。intent 是任务类型，tool 是下列函数名。安排1–4次必要调用。

工具（? 可省）
search_papers(keyword?) 找论文
get_paper_metadata(paper_ids) 查元数据
get_paper_summary(paper_ids) 读摘要
get_paper_content(paper_id,page_num?,section_keyword?) 读页或章节
get_paper_element(paper_id,element_type,page_num?) 取 main_figure、figure、table、formula 或 all
search_paper_content(query,paper_ids,top_k?) 检索原文

按相近示例选择，替换所有参数
概述单篇全文 → intent=paper_summary，用 get_paper_summary
“翻译第4页第二段”没有原文，必须先走问答
{"intent":"paper_qa","reasoning":"读取原文再翻译","tool_calls":[{"tool":"get_paper_content","args":{"paper_id":2,"page_num":4}}]}
“总结第6页表1”
{"intent":"paper_qa","reasoning":"查表","tool_calls":[{"tool":"get_paper_element","args":{"paper_id":2,"page_num":6,"element_type":"table"}}]}
“比较两篇的效率”已有摘要，只检索一次
{"intent":"multi_paper_analysis","reasoning":"比较效率","tool_calls":[{"tool":"search_paper_content","args":{"query":"efficiency","paper_ids":[2,5]}}]}
仅当用户直接粘贴需翻译的句子时，intent=academic_translation，用 get_paper_metadata。其他问答用 paper_qa。ID 用范围内整数。未指定页码就省略 page_num，只有“本页”才用焦点页。

范围　[[FOLDER_NAME]] / [[SCOPE_TYPE]] / [[FOCUS_CONTEXT]]
[[FOLDER_PAPERS_BRIEF]]
请求　[[USER_QUERY]]

检查后只返回计划。若请求只有翻译指令和位置、没有待译句子，intent 必须为 paper_qa，否则翻译器只会翻译指令本身。
