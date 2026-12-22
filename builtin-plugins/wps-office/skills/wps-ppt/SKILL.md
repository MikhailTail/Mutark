---
name: wps-ppt
description: 使用 WPS 演示（PowerPoint）读取幻灯片内容与备注、从结构化大纲或企业模板生成多页 16:9 演示文稿、精准编辑页面并导出逐页预览图进行排版自检。
---

# WPS 演示（PowerPoint）技能指南

## 适用场景
- 提取 `.pptx` / `.ppt` / `.dps` 每页的标题、正文要点、表格与演讲者备注；
- 从大纲或文档一键生成 16:9 演示文稿（内置 `business_blue`、`engineering_dark`、`minimal_light`、`warm_editorial` 4 套主题，也支持传入现有 `.pptx`/`.potx` 复用母版）；
- 编辑既有 PPT（替换文本、更新演讲者备注、插图、复制或删除页）；
- 导出逐页 PNG 进行多模态视觉排版检查，或导出 PDF。

## 标准工作流
1. **规划结构**：每页聚焦一个核心观点，合理搭配 `cover`（封面）、`section`（章节过渡）、`bullets`（要点/右配图）、`two_column`（双栏对比）、`table`（数据表格）与 `summary`（总结）版式，每页要点控制在 3–5 条精炼短句。
2. **生成或编辑**：
   - 新建调用 `wps_ppt_create`（如有企业母版传 `template_path`）；
   - 修改既有文件调用 `wps_ppt_edit`（默认另存 `<原名>_edited.pptx`）。
3. **视觉排版自检（必做）**：生成后调用 `wps_preview_pages` 查看关键页渲染图，确认标题/要点无溢出、无重叠；发现问题立即通过 `wps_ppt_edit` 或重新调整内容修正。
