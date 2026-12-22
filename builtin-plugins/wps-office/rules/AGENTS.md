# WPS 办公插件常驻安全与工作流规则

- **优先使用 WPS 原生 COM 工具**：处理 `.docx`/`.doc`/`.wps`、`.xlsx`/`.xls`/`.et`/`.csv`、`.pptx`/`.ppt`/`.dps` 时，优先调用 `wps-office` MCP 工具（`wps_status`、`wps_word_*`、`wps_excel_*`、`wps_ppt_*`、`wps_convert`、`wps_preview_pages`），不要用破坏性脚本粗暴改写二进制办公文件。
- **默认非破坏性编辑（另存副本）**：修改任何已存在的文档时，默认保留 `in_place=false`，让工具自动输出 `<原名>_edited.<ext>` 副本，并在回复中明确告知用户保存路径；仅在用户明确要求原地覆盖时才传 `in_place=true`。
- **保护用户实时 WPS 窗口**：当用户提到“当前打开的文档”时，先调用 `wps_status` 获取实时文档路径。**严禁**强杀 `wps.exe`/`et.exe`/`wpp.exe` 进程，也不要关闭用户未涉及的标签页。
- **公式真实重算与错漏校验**：写入 Excel 公式后，必须检查工具返回的 `formula_errors`（`#REF!`、`#NAME?`、`#VALUE!`、`#DIV/0!`、`#N/A`），若存在错误需立即修复并重算。
- **生成文档后的视觉自检**：创建重要 Word 报告或 PPT 演示文稿后，主动调用 `wps_preview_pages` 导出关键页 PNG 进行视觉检查，确认无文字溢出、表格截断或元素重叠后再交付给用户。
