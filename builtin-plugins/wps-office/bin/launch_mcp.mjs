#!/usr/bin/env node
/**
 * Mutark 内置 WPS 办公插件 MCP 服务器（零外部依赖 JSON-RPC 2.0 over stdio）
 *
 * 底层通过 Windows 原生 PowerShell + WPS/Office COM 驱动（kwps / ket / kwpp，自动回退 MS Office），
 * 内置串行队列锁、超时保护、UTF-8 文件级 IPC，以及默认“另存副本（_edited）”的非破坏性编辑保护。
 */

import { spawn } from 'node:child_process'
import { randomUUID } from 'node:crypto'
import { existsSync, mkdirSync, readFileSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { dirname, join, resolve } from 'node:path'
import { createInterface } from 'node:readline'
import { fileURLToPath } from 'node:url'

const __filename = fileURLToPath(import.meta.url)
const __dirname = dirname(__filename)
const PLUGIN_ROOT = resolve(__dirname, '..')
const DISPATCH_PS1 = join(PLUGIN_ROOT, 'runtime', 'dispatch.ps1')

// 解析 --data_dir=... 参数
let DATA_DIR = join(tmpdir(), 'mutark-wps-office')
for (const arg of process.argv.slice(2)) {
  if (arg.startsWith('--data_dir=')) {
    const val = arg.slice('--data_dir='.length).trim()
    if (val) DATA_DIR = val
  }
}
const TMP_DIR = join(DATA_DIR, 'tmp')
try {
  mkdirSync(TMP_DIR, { recursive: true })
} catch {
  /* ignore */
}

// ── 串行 COM 队列（防止并发拉起多个 WPS 实例冲突） ─────────────────
let comQueue = Promise.resolve()

function enqueueCom(fn) {
  const next = comQueue.then(fn, fn)
  comQueue = next.then(
    () => undefined,
    () => undefined,
  )
  return next
}

function runPowerShellAction(payload, timeoutMs = 120_000) {
  if (process.platform !== 'win32') {
    return Promise.reject(new Error('WPS Office COM 自动化当前仅支持 Windows 平台。'))
  }
  return enqueueCom(() => {
    return new Promise((resolvePromise, rejectPromise) => {
      const id = randomUUID().replace(/-/g, '')
      const inPath = join(TMP_DIR, `req_${id}.json`)
      const outPath = join(TMP_DIR, `res_${id}.json`)

      try {
        mkdirSync(TMP_DIR, { recursive: true })
        writeFileSync(inPath, JSON.stringify(payload), 'utf-8')
      } catch (err) {
        rejectPromise(new Error(`写入临时请求失败: ${err.message}`))
        return
      }

      const cleanup = () => {
        try {
          if (existsSync(inPath)) rmSync(inPath, { force: true })
        } catch {
          /* ignore */
        }
        try {
          if (existsSync(outPath)) rmSync(outPath, { force: true })
        } catch {
          /* ignore */
        }
      }

      const psArgs = [
        '-NoProfile',
        '-NonInteractive',
        '-ExecutionPolicy',
        'Bypass',
        '-File',
        DISPATCH_PS1,
        '-PayloadPath',
        inPath,
        '-OutputPath',
        outPath,
      ]

      const child = spawn('powershell.exe', psArgs, {
        stdio: ['ignore', 'pipe', 'pipe'],
        windowsHide: true,
      })
      activeChildren.add(child)
      child.once('exit', () => activeChildren.delete(child))

      let stderr = ''
      let stdout = ''
      let settled = false

      const timer = setTimeout(() => {
        if (settled) return
        settled = true
        try {
          child.kill()
        } catch {
          /* ignore */
        }
        cleanup()
        rejectPromise(new Error(`WPS COM 执行超时（>${Math.round(timeoutMs / 1000)}s），请检查 WPS 是否有未关闭的弹窗。`))
      }, timeoutMs)

      child.stdout.on('data', chunk => {
        stdout += String(chunk)
      })
      child.stderr.on('data', chunk => {
        stderr += String(chunk)
      })

      child.on('error', err => {
        if (settled) return
        settled = true
        clearTimeout(timer)
        cleanup()
        rejectPromise(new Error(`启动 PowerShell 失败: ${err.message}`))
      })

      child.on('close', code => {
        if (settled) return
        settled = true
        clearTimeout(timer)
        try {
          if (existsSync(outPath)) {
            const raw = readFileSync(outPath, 'utf-8').replace(/^\uFEFF/, '')
            const parsed = JSON.parse(raw)
            cleanup()
            if (parsed && parsed.ok) {
              resolvePromise(parsed.data)
            } else {
              rejectPromise(new Error(parsed?.error || `WPS COM 返回错误 (code ${code})`))
            }
            return
          }
          cleanup()
          rejectPromise(new Error(stderr.trim() || stdout.trim() || `PowerShell 异常退出 (code ${code})`))
        } catch (err) {
          cleanup()
          rejectPromise(new Error(`解析 WPS COM 输出失败: ${err.message}`))
        }
      })
    })
  })
}

// ── 工具定义（16 个 Phase 1 核心工具） ───────────────────────────────
const TOOLS = [
  // ── 公共工具 ──
  {
    name: 'wps_status',
    description:
      '检测本机 WPS Office（kwps/ket/kwpp）与 Microsoft Office COM 可用性、正在运行的办公进程，以及当前屏幕上已打开的 Word/Excel/PPT 文档列表。',
    annotations: { readOnlyHint: true },
    inputSchema: {
      type: 'object',
      properties: {},
    },
  },
  {
    name: 'wps_convert',
    description:
      '通过 WPS 原生引擎转换文档格式：支持 Word/Excel/PPT 导出为 PDF 或逐页 PNG，以及将旧格式（.wps/.et/.dps/.doc/.xls/.ppt）转为现代 OOXML（.docx/.xlsx/.pptx）。',
    annotations: { readOnlyHint: false },
    inputSchema: {
      type: 'object',
      required: ['file_path', 'target_format'],
      properties: {
        file_path: { type: 'string', description: '源文档绝对路径' },
        target_format: {
          type: 'string',
          enum: ['pdf', 'png', 'docx', 'xlsx', 'pptx', 'csv', 'doc', 'xls', 'ppt', 'rtf', 'txt'],
          description: '目标格式',
        },
        output_path: { type: 'string', description: '输出文件路径（非 png 时可选，默认同目录同名）' },
        output_dir: { type: 'string', description: 'target_format=png 时的输出目录（可选）' },
        pages: { type: 'array', items: { type: 'integer' }, description: 'target_format=png 时指定导出的页码（1-indexed）' },
        width: { type: 'integer', description: '导出 PNG 的目标宽度像素（默认 1280）' },
      },
    },
  },
  {
    name: 'wps_preview_pages',
    description:
      '将 Word / Excel / PowerPoint 的指定页面导出为 PNG 缩略图并直接返回图像块，供多模态模型视觉自检排版（文字溢出、表格截断、元素遮挡等）。单次最多 8 页。',
    annotations: { readOnlyHint: true },
    inputSchema: {
      type: 'object',
      required: ['file_path'],
      properties: {
        file_path: { type: 'string', description: '文档绝对路径（.docx/.doc/.wps/.xlsx/.xls/.et/.pptx/.ppt/.dps）' },
        pages: { type: 'array', items: { type: 'integer' }, description: '指定页码列表（1-indexed，最多 8 页）' },
        start_page: { type: 'integer', description: '起始页码（默认 1，未传 pages 时生效）' },
        end_page: { type: 'integer', description: '结束页码（默认 start_page+2，最多 8 页）' },
        width: { type: 'integer', description: '预览图宽度像素（默认 1280）' },
      },
    },
  },

  // ── WPS 文字（Word） ──
  {
    name: 'wps_word_read',
    description: '结构化读取 Word/WPS 文字文档（.docx/.doc/.wps）：返回页数、字数、标题大纲、分页段落、表格二维数组与现有批注。',
    annotations: { readOnlyHint: true },
    inputSchema: {
      type: 'object',
      required: ['file_path'],
      properties: {
        file_path: { type: 'string', description: 'Word 文档绝对路径' },
        start_paragraph: { type: 'integer', description: '起始段落号（1-indexed，默认 1）' },
        max_paragraphs: { type: 'integer', description: '单次最多读取段落数（默认 120）' },
        include_tables: { type: 'boolean', description: '是否提取表格内容（默认 true）' },
        include_comments: { type: 'boolean', description: '是否提取文档批注（默认 true）' },
      },
    },
  },
  {
    name: 'wps_word_create',
    description:
      '创建规范排版的 Word 文档（.docx）：支持传入 Markdown 文本或结构化 sections（标题、段落、要点、表格、图片），自动应用中文商务排版（微软雅黑、行距、带表头着色的表格、页码）。',
    annotations: { readOnlyHint: false },
    inputSchema: {
      type: 'object',
      required: ['output_path'],
      properties: {
        output_path: { type: 'string', description: '输出 .docx 绝对路径' },
        title: { type: 'string', description: '文档主标题（可选）' },
        subtitle: { type: 'string', description: '副标题/日期/作者行（可选）' },
        markdown: { type: 'string', description: 'Markdown 正文（支持 #/##/### 标题、列表、表格）' },
        sections: {
          type: 'array',
          description: '结构化章节数组（可与 markdown 二选一或组合）',
          items: {
            type: 'object',
            properties: {
              heading: { type: 'string' },
              level: { type: 'integer', description: '1/2/3' },
              paragraphs: { type: 'array', items: { type: 'string' } },
              bullets: { type: 'array', items: { type: 'string' } },
              table: { type: 'array', items: { type: 'array', items: { type: 'string' } } },
              image_path: { type: 'string' },
            },
          },
        },
        font_name: { type: 'string', description: '字体名（默认 微软雅黑）' },
        page_numbers: { type: 'boolean', description: '是否添加底部居中页码（默认 true）' },
      },
    },
  },
  {
    name: 'wps_word_replace',
    description:
      '在已有 Word 文档中批量查找替换文本并保留原有格式。默认另存为副本（<原名>_edited.docx），不覆盖原文件，除非显式传 in_place=true 或指定 output_path。',
    annotations: { readOnlyHint: false },
    inputSchema: {
      type: 'object',
      required: ['file_path', 'replacements'],
      properties: {
        file_path: { type: 'string', description: '源 Word 文件绝对路径' },
        replacements: {
          type: 'array',
          items: {
            type: 'object',
            required: ['find', 'replace'],
            properties: {
              find: { type: 'string' },
              replace: { type: 'string' },
              match_case: { type: 'boolean' },
            },
          },
        },
        output_path: { type: 'string', description: '可选输出路径' },
        in_place: { type: 'boolean', description: '是否原地覆盖（默认 false，另存副本）' },
      },
    },
  },
  {
    name: 'wps_word_insert',
    description:
      '向已有 Word 文档插入段落、标题、美化表格或自动适配页宽的图片（支持末尾、开头或指定锚点文本之后）。默认另存为副本（<原名>_edited.docx）。',
    annotations: { readOnlyHint: false },
    inputSchema: {
      type: 'object',
      required: ['file_path'],
      properties: {
        file_path: { type: 'string', description: '源 Word 文件绝对路径' },
        position: { type: 'string', enum: ['end', 'start', 'after_text'], description: '插入位置（默认 end）' },
        after_text: { type: 'string', description: 'position=after_text 时的锚点文本' },
        heading: { type: 'string', description: '可选插入标题' },
        text: { type: 'string', description: '可选插入正文段落' },
        table: { type: 'array', items: { type: 'array', items: { type: 'string' } }, description: '可选插入二维表格' },
        image_path: { type: 'string', description: '可选插入图片绝对路径' },
        output_path: { type: 'string', description: '可选输出路径' },
        in_place: { type: 'boolean', description: '是否原地覆盖（默认 false，另存副本）' },
      },
    },
  },
  {
    name: 'wps_word_comment',
    description:
      '审阅批注模式：在 Word 文档指定文本或段落上添加批注（Comment）而不改动原文内容。默认另存为副本（<原名>_edited.docx）。',
    annotations: { readOnlyHint: false },
    inputSchema: {
      type: 'object',
      required: ['file_path', 'comments'],
      properties: {
        file_path: { type: 'string', description: '源 Word 文件绝对路径' },
        comments: {
          type: 'array',
          items: {
            type: 'object',
            required: ['comment'],
            properties: {
              target_text: { type: 'string', description: '要挂载批注的原文片段' },
              paragraph_index: { type: 'integer', description: '或指定段落序号（1-indexed）' },
              comment: { type: 'string', description: '批注内容' },
            },
          },
        },
        output_path: { type: 'string', description: '可选输出路径' },
        in_place: { type: 'boolean', description: '是否原地覆盖（默认 false，另存副本）' },
      },
    },
  },

  // ── WPS 表格（Excel） ──
  {
    name: 'wps_excel_inspect',
    description:
      '探查 Excel/WPS 表格工作簿结构（.xlsx/.xls/.et/.csv）：列出所有 Sheet、已用区域、表头、样本行，并自动扫描公式错误（#REF!/#NAME?/#VALUE!/#DIV/0! 等）。',
    annotations: { readOnlyHint: true },
    inputSchema: {
      type: 'object',
      required: ['file_path'],
      properties: {
        file_path: { type: 'string', description: 'Excel 文件绝对路径' },
        sample_rows: { type: 'integer', description: '每个 Sheet 返回的样本数据行数（默认 10）' },
        check_errors: { type: 'boolean', description: '是否扫描公式错误（默认 true）' },
      },
    },
  },
  {
    name: 'wps_excel_read',
    description: '按指定 Sheet 与单元格区域（如 A1:F50）读取 Excel 数据值与可选公式。',
    annotations: { readOnlyHint: true },
    inputSchema: {
      type: 'object',
      required: ['file_path'],
      properties: {
        file_path: { type: 'string', description: 'Excel 文件绝对路径' },
        sheet_name: { type: 'string', description: '工作表名称（省略则默认第一个 Sheet）' },
        range: { type: 'string', description: 'A1 区域（如 A1:G50，省略则读取 UsedRange）' },
        include_formulas: { type: 'boolean', description: '是否同时返回原始公式矩阵（默认 false）' },
      },
    },
  },
  {
    name: 'wps_excel_write',
    description:
      '新建或修改 Excel 工作簿：支持批量写入二维数组 values、追加行 append_rows、按坐标写入单元格/公式 cells（以 = 开头自动识别为公式），通过 WPS 真实重算并校验公式错误。修改已有文件时默认另存副本（<原名>_edited.xlsx）。',
    annotations: { readOnlyHint: false },
    inputSchema: {
      type: 'object',
      properties: {
        file_path: { type: 'string', description: '已有文件路径（或新建目标路径）' },
        output_path: { type: 'string', description: '可选输出路径' },
        in_place: { type: 'boolean', description: '修改已有文件时是否原地覆盖（默认 false，另存副本）' },
        sheet_name: { type: 'string', description: '目标工作表名（不存在时自动创建）' },
        start_cell: { type: 'string', description: 'values 矩阵写入起始单元格（默认 A1）' },
        values: {
          type: 'array',
          description: '二维数组（支持字符串、数字或以 = 开头的 Excel 公式）',
          items: { type: 'array', items: {} },
        },
        append_rows: {
          type: 'array',
          description: '在已有数据末尾追加的二维行数组',
          items: { type: 'array', items: {} },
        },
        cells: {
          type: 'object',
          description: '按坐标精准写入的键值映射，如 { "E2": "=SUM(B2:D2)", "E10": "=AVERAGE(E2:E9)" }',
        },
        auto_fit: { type: 'boolean', description: '写入后是否自动调整列宽（默认 true）' },
      },
    },
  },
  {
    name: 'wps_excel_format',
    description:
      '一键美化 Excel 表格：应用微软雅黑字体、边框、表头底色加粗、斑马纹、自定义数字格式（千分位/百分比/货币）、自动筛选、冻结首行与自适应列宽。默认另存为副本。',
    annotations: { readOnlyHint: false },
    inputSchema: {
      type: 'object',
      required: ['file_path'],
      properties: {
        file_path: { type: 'string', description: '源 Excel 文件绝对路径' },
        sheet_name: { type: 'string', description: '工作表名称（省略则默认第一个 Sheet）' },
        range: { type: 'string', description: '格式化区域（省略则格式化整个 UsedRange）' },
        header_bg_hex: { type: 'string', description: '表头背景色 HEX（默认 1F4E79）' },
        freeze_header: { type: 'boolean', description: '是否冻结首行（默认 true）' },
        auto_filter: { type: 'boolean', description: '是否开启自动筛选（默认 true）' },
        zebra_stripes: { type: 'boolean', description: '是否启用斑马纹隔行底色（默认 true）' },
        number_formats: {
          type: 'object',
          description: '区域数字格式映射，如 { "C2:C100": "#,##0.00", "D2:D100": "0.0%" }',
        },
        output_path: { type: 'string', description: '可选输出路径' },
        in_place: { type: 'boolean', description: '是否原地覆盖（默认 false，另存副本）' },
      },
    },
  },
  {
    name: 'wps_excel_chart',
    description: '在 Excel 工作表中基于指定数据区域生成嵌入式图表（柱状图/条形图/折线图/饼图/面积图/散点图）。默认另存为副本。',
    annotations: { readOnlyHint: false },
    inputSchema: {
      type: 'object',
      required: ['file_path'],
      properties: {
        file_path: { type: 'string', description: '源 Excel 文件绝对路径' },
        sheet_name: { type: 'string', description: '工作表名称（默认第一个 Sheet）' },
        data_range: { type: 'string', description: '数据源区域（如 A1:D8，省略则取 UsedRange）' },
        chart_type: { type: 'string', enum: ['column', 'bar', 'line', 'pie', 'area', 'scatter'], description: '图表类型（默认 column）' },
        title: { type: 'string', description: '图表标题' },
        left: { type: 'number', description: '图表左侧偏移 pt（默认 380）' },
        top: { type: 'number', description: '图表顶部偏移 pt（默认 20）' },
        width: { type: 'number', description: '图表宽度 pt（默认 460）' },
        height: { type: 'number', description: '图表高度 pt（默认 280）' },
        output_path: { type: 'string', description: '可选输出路径' },
        in_place: { type: 'boolean', description: '是否原地覆盖（默认 false，另存副本）' },
      },
    },
  },

  // ── WPS 演示（PowerPoint） ──
  {
    name: 'wps_ppt_read',
    description: '结构化读取 PowerPoint/WPS 演示文稿（.pptx/.ppt/.dps）：返回每页标题、文本块、表格数据与演讲者备注。',
    annotations: { readOnlyHint: true },
    inputSchema: {
      type: 'object',
      required: ['file_path'],
      properties: {
        file_path: { type: 'string', description: 'PPT 文件绝对路径' },
      },
    },
  },
  {
    name: 'wps_ppt_create',
    description:
      '根据结构化大纲生成整套 16:9 演示文稿（.pptx）：内置 4 套主题配色（business_blue/engineering_dark/minimal_light/warm_editorial），支持封面、章节页、要点页、双栏对比页、表格页、图文页、演讲者备注，也支持传入现有 .pptx/.potx 模板复用母版。',
    annotations: { readOnlyHint: false },
    inputSchema: {
      type: 'object',
      required: ['output_path', 'slides'],
      properties: {
        output_path: { type: 'string', description: '输出 .pptx 绝对路径' },
        theme: {
          type: 'string',
          enum: ['business_blue', 'engineering_dark', 'minimal_light', 'warm_editorial'],
          description: '内置主题（默认 business_blue）',
        },
        template_path: { type: 'string', description: '可选现有 .pptx/.potx 模板路径（复用其母版）' },
        slides: {
          type: 'array',
          items: {
            type: 'object',
            properties: {
              layout: { type: 'string', enum: ['cover', 'section', 'bullets', 'two_column', 'table', 'summary'] },
              title: { type: 'string' },
              subtitle: { type: 'string' },
              bullets: { type: 'array', items: { type: 'string' } },
              left_title: { type: 'string' },
              right_title: { type: 'string' },
              left_bullets: { type: 'array', items: { type: 'string' } },
              right_bullets: { type: 'array', items: { type: 'string' } },
              table: { type: 'array', items: { type: 'array', items: { type: 'string' } } },
              image_path: { type: 'string' },
              notes: { type: 'string', description: '演讲者备注' },
            },
          },
        },
      },
    },
  },
  {
    name: 'wps_ppt_edit',
    description:
      '编辑已有 PPT 演示文稿：支持全篇或指定页查找替换文本、更新演讲者备注、插入图片、复制或删除指定页。默认另存为副本（<原名>_edited.pptx）。',
    annotations: { readOnlyHint: false },
    inputSchema: {
      type: 'object',
      required: ['file_path'],
      properties: {
        file_path: { type: 'string', description: '源 PPT 文件绝对路径' },
        slide_index: { type: 'integer', description: '指定页码（1-indexed，省略时 replacements 作用于全部页面）' },
        replacements: {
          type: 'array',
          items: {
            type: 'object',
            required: ['find', 'replace'],
            properties: {
              find: { type: 'string' },
              replace: { type: 'string' },
            },
          },
        },
        notes: { type: 'string', description: '更新指定 slide_index 的演讲者备注' },
        image_path: { type: 'string', description: '向指定 slide_index 插入图片' },
        image_left: { type: 'number', description: '图片左坐标 pt（默认 520）' },
        image_top: { type: 'number', description: '图片顶坐标 pt（默认 120）' },
        image_width: { type: 'number', description: '图片宽度 pt（默认 380）' },
        delete_slide: { type: 'boolean', description: '删除指定 slide_index' },
        duplicate_slide: { type: 'boolean', description: '复制指定 slide_index' },
        output_path: { type: 'string', description: '可选输出路径' },
        in_place: { type: 'boolean', description: '是否原地覆盖（默认 false，另存副本）' },
      },
    },
  },
]

const ACTION_MAP = {
  wps_status: 'status',
  wps_convert: 'convert',
  wps_preview_pages: 'preview_pages',
  wps_word_read: 'word_read',
  wps_word_create: 'word_create',
  wps_word_replace: 'word_replace',
  wps_word_insert: 'word_insert',
  wps_word_comment: 'word_comment',
  wps_excel_inspect: 'excel_inspect',
  wps_excel_read: 'excel_read',
  wps_excel_write: 'excel_write',
  wps_excel_format: 'excel_format',
  wps_excel_chart: 'excel_chart',
  wps_ppt_read: 'ppt_read',
  wps_ppt_create: 'ppt_create',
  wps_ppt_edit: 'ppt_edit',
}

async function handleToolCall(name, args) {
  const action = ACTION_MAP[name]
  if (!action) {
    return {
      isError: true,
      content: [{ type: 'text', text: `未知工具: ${name}` }],
    }
  }

  try {
    const payload = { action, ...(args && typeof args === 'object' ? args : {}) }
    const data = await runPowerShellAction(payload)

    // wps_preview_pages 直接回传 base64 PNG 图片块供模型与用户视觉检查
    if (name === 'wps_preview_pages' && data && Array.isArray(data.exported)) {
      const content = [
        {
          type: 'text',
          text: JSON.stringify(
            {
              source_path: data.source_path,
              total_pages: data.total_pages,
              rendered_pages: data.exported.map(e => ({ page: e.page, path: e.path, bytes: e.bytes })),
              prog_id: data.prog_id,
            },
            null,
            2,
          ),
        },
      ]
      for (const item of data.exported) {
        if (item?.path && existsSync(item.path)) {
          const b64 = readFileSync(item.path).toString('base64')
          content.push({
            type: 'image',
            data: b64,
            mimeType: 'image/png',
          })
        }
      }
      return { content, isError: false }
    }

    return {
      content: [{ type: 'text', text: JSON.stringify(data, null, 2) }],
      isError: false,
    }
  } catch (err) {
    return {
      isError: true,
      content: [{ type: 'text', text: `WPS 工具执行失败 (${name}): ${err.message}` }],
    }
  }
}

// ── JSON-RPC 2.0 Stdio 协议循环 ─────────────────────────────────────
function send(msg) {
  process.stdout.write(JSON.stringify(msg) + '\n')
}

const activeChildren = new Set()

function killActiveChildren() {
  for (const child of activeChildren) {
    try {
      if (process.platform === 'win32' && child.pid) {
        const tk = spawn('taskkill', ['/F', '/T', '/PID', String(child.pid)], { stdio: 'ignore', windowsHide: true })
        tk.unref()
      } else {
        child.kill()
      }
    } catch {
      /* ignore */
    }
  }
  activeChildren.clear()
}

const rl = createInterface({ input: process.stdin, crlfDelay: Infinity })
rl.on('close', () => {
  killActiveChildren()
  process.exit(0)
})
process.on('SIGINT', () => {
  killActiveChildren()
  process.exit(0)
})
process.on('SIGTERM', () => {
  killActiveChildren()
  process.exit(0)
})

rl.on('line', async line => {
  const trimmed = line.trim()
  if (!trimmed) return
  let req
  try {
    req = JSON.parse(trimmed)
  } catch {
    return
  }

  const { id, method, params } = req
  // 通知消息无需响应
  if (id === undefined || id === null) {
    return
  }

  try {
    if (method === 'initialize') {
      send({
        jsonrpc: '2.0',
        id,
        result: {
          protocolVersion: '2024-11-05',
          capabilities: { tools: {} },
          serverInfo: { name: 'wps-office', version: '0.1.0' },
        },
      })
      return
    }
    if (method === 'ping') {
      send({ jsonrpc: '2.0', id, result: {} })
      return
    }
    if (method === 'tools/list') {
      send({ jsonrpc: '2.0', id, result: { tools: TOOLS } })
      return
    }
    if (method === 'tools/call') {
      const toolName = params?.name
      const toolArgs = params?.arguments ?? {}
      const res = await handleToolCall(toolName, toolArgs)
      send({ jsonrpc: '2.0', id, result: res })
      return
    }

    send({
      jsonrpc: '2.0',
      id,
      error: { code: -32601, message: `Method not found: ${method}` },
    })
  } catch (err) {
    send({
      jsonrpc: '2.0',
      id,
      error: { code: -32603, message: err?.message || 'Internal error' },
    })
  }
})
