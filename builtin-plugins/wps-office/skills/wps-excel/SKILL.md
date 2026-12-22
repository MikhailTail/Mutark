---
name: wps-excel
description: 使用 WPS 表格（Excel）探查工作簿结构、按区域读写数据与公式、触发真实重算并校验公式错误、一键美化表格样式及生成嵌入式图表。
---

# WPS 表格（Excel）技能指南

## 适用场景
- 探查 `.xlsx` / `.xls` / `.et` / `.csv` 的 Sheet 列表、表头、样本行与潜在公式错误；
- 批量写入数据、追加行、写入 Excel 公式（`SUM`、`AVERAGE`、`SUMIFS`、`XLOOKUP` 等）并由 WPS 真实重算；
- 一键美化表格（表头配色、边框、斑马纹、数字格式、冻结首行、自动筛选、自适应列宽）；
- 基于数据区域生成柱状图、折线图、饼图等嵌入式图表。

## 标准工作流
1. **先探查再读取**：调用 `wps_excel_inspect` 获取全部 Sheet、`used_range`、表头及 `formula_errors`；按需用 `wps_excel_read` 精确读取目标区域（带 `include_formulas=true` 查看原公式）。
2. **写入与公式校验**：调用 `wps_excel_write` 写入二维数组 `values`、追加 `append_rows` 或用 `cells` 写入公式（以 `=` 开头）。检查返回的 `formula_errors`，确保无 `#REF!`/`#NAME?`/`#VALUE!`/`#DIV/0!`。
3. **美化与图表**：调用 `wps_excel_format` 统一表头、数字格式、冻结首行和自适应列宽；如需可视化调用 `wps_excel_chart`。
4. **安全策略**：修改已有工作簿默认另存为 `<原名>_edited.xlsx`，除非用户明确要求原地保存（`in_place=true`）。
