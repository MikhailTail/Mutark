import { describe, expect, test } from 'bun:test'
import { BashTool, truncateOutput } from '../src/runtime/tools/builtin.ts'
import { normalizeToolResult, type ToolContext } from '../src/runtime/tools/Tool.ts'

const win = process.platform === 'win32'
const utf8 = '[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false); '

async function run(command: string, ctx: Partial<ToolContext> = {}, timeout = 8) {
  return normalizeToolResult(await BashTool.execute({ command, timeout }, {
    cwd: process.cwd(), agentId: 'bash-preview-test', signal: new AbortController().signal, ...ctx,
  }))
}

describe('Bash 启动日志', () => {
  test('description 仅供展示，审批仍显示实际命令', () => {
    const input = { command: 'exit 7', description: '检查退出码' }
    expect(BashTool.inputSchema.parse(input)).toEqual(input)
    expect(BashTool.displayName?.(input)).toBe('Bash: exit 7')
  })

  test('跨块解码中文，运行中可见首行，结束时补齐累计快照', async () => {
    const previews: string[] = []
    // 在「中」的第一个 UTF-8 字节后停顿，确保不完整字符不会被提前解码。
    const command = win
      ? "$out = [Console]::OpenStandardOutput(); $b = [Text.Encoding]::UTF8.GetBytes(\"首行`n中文\"); " +
        '$out.Write($b,0,8); $out.Flush(); Start-Sleep -Milliseconds 500; $out.Write($b,8,5)'
      : "printf '首行\\n\\xe4'; sleep 0.5; printf '\\xb8\\xad文'"
    const result = await run(command, { previewOutput: s => previews.push(s) })
    expect(previews[0]).toBe('首行\n')
    expect(previews.at(-1)).toBe('首行\n中文')
    expect(result).toEqual({ content: 'exit 0\n首行\n中文', isError: false })
  })

  test('保留 stderr 分隔符和退出码，仅预览去除 ANSI 颜色', async () => {
    const previews: string[] = []
    const command = win
      ? utf8 + "[Console]::Write('启动'); [Console]::Error.Write(([char]27).ToString() + '[31m失败' + [char]27 + '[0m'); exit 7"
      : "printf '启动'; printf '\\033[31m失败\\033[0m' >&2; exit 7"
    const result = await run(command, { previewOutput: s => previews.push(s) })
    expect(previews.at(-1)).toBe('启动\n--- stderr ---\n失败')
    expect(result).toEqual({ content: 'exit 7\n启动\n--- stderr ---\n\x1b[31m失败\x1b[0m', isError: true })
  })

  test('大输出保留头尾和准确的省略量，预览与最终输出分别限长', async () => {
    const previews: string[] = []
    const command = win
      ? "[Console]::Write('HEAD' + ('A' * 250000) + 'TAIL')"
      : "printf 'HEAD%0250000dTAIL' 0 | tr 0 A"
    const result = await run(command, { previewOutput: s => previews.push(s) })
    const full = 'HEAD' + 'A'.repeat(250_000) + 'TAIL'
    expect(result.content).toBe('exit 0\n' + truncateOutput(full))
    expect(previews.at(-1)).toBe(truncateOutput(full, 6_000))
    expect(previews.every(s => s.length < 6_100)).toBe(true)
  })

  test('收到运行中预览后可中止，后续不再推送', async () => {
    const controller = new AbortController()
    const previews: string[] = []
    const command = win ? "[Console]::Write('ready'); Start-Sleep -Seconds 8" : "printf ready; exec sleep 8"
    const result = await run(command, {
      signal: controller.signal,
      previewOutput: s => { previews.push(s); controller.abort() },
    })
    expect(result).toEqual({ content: '已中止', isError: true })
    expect(previews).toEqual(['ready'])
  })

  test('无回调时仍按秒超时并保留已有输出', async () => {
    const command = win ? "[Console]::Write('ready'); Start-Sleep -Seconds 8" : "printf ready; exec sleep 8"
    const result = await run(command, {}, 2)
    expect(result.content).toMatch(/^exit \d+\n\[命令超过 2s 被终止；可传更大的 timeout（秒，最大 600）\]\nready$/)
    expect(result.isError).toBe(true)
  })
})
