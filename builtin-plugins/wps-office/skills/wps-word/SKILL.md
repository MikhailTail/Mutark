---
name: wps-word
description: 使用 WPS 文字（Word）读取、生成排版规范的中文 Word 文档、批量查找替换、插入表格与图片、以及添加非破坏性审阅批注。
---

# WPS 文字（Word）技能指南

## 适用场景
- 读取 `.docx` / `.doc` / `.wps` 的标题大纲、段落正文、表格与已有批注；
- 根据 Markdown 或结构化章节生成排版美观的商务/技术报告、方案、纪要；
- 批量查找替换、在指定锚点后插入章节/表格/图片；
- 以**审阅批注**方式提出修改建议而不直接改动原文。

## 标准工作流
1. **探查与读取**：先调用 `wps_word_read`（大文档使用 `start_paragraph` 与 `max_paragraphs` 分页读取，避免撑爆上下文）。
2. **新建文档**：调用 `wps_word_create`，推荐提供 `title`、`subtitle` + `sections` 或 `markdown`，自动套用微软雅黑、行距、着色表格和页脚页码。
3. **非破坏性修改**：
   - 查找替换用 `wps_word_replace`；
   - 插入内容/表格/图片用 `wps_word_insert`；
   - 审阅建议用 `wps_word_comment`；
   - 默认不覆盖原文件，自动生成 `<原名>_edited.docx`。
4. **视觉自检**：生成或大改后调用 `wps_preview_pages` 检查首页与关键表格页排版；如需交付定稿可调用 `wps_convert(target_format="pdf")`。
