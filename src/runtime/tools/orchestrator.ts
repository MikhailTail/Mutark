/**
 * 工具编排器 —— 决定一批工具调用如何执行
 *
 * 参考 cc-haha src/services/tools/toolOrchestration.ts 的思路，自研重写：
 *   - 只读工具：并行执行（限并发，默认 8）
 *   - 写工具：作为栅栏串行执行；遇到写工具时，先等前面的只读批次完成
 *   - shell 工具：独占执行，前后都不能有并发
 *
 * 执行顺序语义：一批 tool_calls 保持模型给出的顺序，但相邻的只读调用会被
 * 合并成并发组。写/shell 会把执行切成多个阶段。
 *
 * 注意：这里只负责「调度」，不负责权限。权限检查由 runtime 在调用前注入
 * （通过 ToolContext.requestPermission）。
 */

import { normalizeToolResult, type Tool, type ToolContext, type ToolResult } from './Tool.js'

export interface ToolCall {
  toolUseId: string
  name: string
  input: Record<string, unknown>
  /** 已在调度前经用户审批放行 */
  alreadyApproved?: boolean
}

export interface ToolCallOutcome {
  toolUseId: string
  name: string
  result: ToolResult
}

export interface OrchestrateOptions {
  /** 单批只读工具的最大并发数，默认 8 */
  maxConcurrency?: number
  /** 是否把 write 视为栅栏（串行）。默认 true */
  writeSerial?: boolean
  onStart?: (call: ToolCall, startedAt: number) => void
  onPreview?: (toolUseId: string, snapshot: string) => void
  onFinish?: (outcome: ToolCallOutcome, timing?: { startedAt: number; finishedAt: number; durationMs: number }) => void
}

/** 把一批调用切成执行阶段：只读组 / 单个写 / 单个 shell */
type Stage =
  | { kind: 'read_batch'; calls: ToolCall[] }
  | { kind: 'serial'; call: ToolCall }

function isShell(tool: Tool): boolean {
  return tool.category === 'shell' || !tool.isReadOnly
}

export function planStages(
  calls: ToolCall[],
  toolMap: Map<string, Tool>,
  writeSerial: boolean,
): Stage[] {
  const stages: Stage[] = []
  let readBatch: ToolCall[] = []

  const flushReads = () => {
    if (readBatch.length > 0) {
      stages.push({ kind: 'read_batch', calls: readBatch })
      readBatch = []
    }
  }

  for (const call of calls) {
    const tool = toolMap.get(call.name)
    if (!tool) {
      // 未知工具：作为串行阶段，产生错误结果
      flushReads()
      stages.push({ kind: 'serial', call })
      continue
    }

    if (tool.isFence || tool.isTerminal || tool.isConcurrencySafe === false) {
      // 栅栏 / 终局 / 显式禁止并发的工具必须独占串行，避免互相覆盖交互弹窗或竞态修改状态
      flushReads()
      stages.push({ kind: 'serial', call })
    } else if (tool.isReadOnly && !isShell(tool)) {
      readBatch.push(call)
    } else if (!writeSerial && tool.category === 'write') {
      // 允许写并发的模式（默认关闭）
      readBatch.push(call)
    } else {
      flushReads()
      stages.push({ kind: 'serial', call })
    }
  }
  flushReads()
  return stages
}

async function runWithConcurrency<T>(
  items: T[],
  max: number,
  worker: (item: T) => Promise<void>,
): Promise<void> {
  let idx = 0
  const runners: Promise<void>[] = []
  const n = Math.max(1, Math.min(max, items.length))
  for (let i = 0; i < n; i++) {
    runners.push(
      (async () => {
        while (true) {
          const cur = idx++
          if (cur >= items.length) return
          await worker(items[cur] as T)
        }
      })(),
    )
  }
  await Promise.all(runners)
}

/**
 * 执行一批工具调用，返回与输入顺序一致的结果。
 */
export async function orchestrateTools(
  calls: ToolCall[],
  tools: Tool[],
  ctx: ToolContext,
  opts: OrchestrateOptions = {},
): Promise<ToolCallOutcome[]> {
  const maxConcurrency = opts.maxConcurrency ?? 8
  const writeSerial = opts.writeSerial ?? true
  const toolMap = new Map(tools.map(t => [t.name, t]))
  const outcomes = new Map<string, ToolCallOutcome>()

  const execOne = async (call: ToolCall): Promise<void> => {
    const { toolUseId, name } = call
    const tool = toolMap.get(name)
    if (tool && call.input && (call.input as Record<string, unknown>).__parseError === true) {
      const truncated = (call.input as Record<string, unknown>).__truncated === true
      const content = truncated
        ? `工具「${name}」的参数 JSON 因单次输出长度达到上限（max_tokens）被截断，无法解析。请拆分为多次较小的调用（例如先用 Write 写入骨架，再用 Edit 分段补充）。`
        : `工具「${name}」的参数 JSON 格式无效，无法解析。请检查引号/转义或缩短单次内容后重试。`
      const outcome = { toolUseId, name, result: { content, isError: true } }
      outcomes.set(toolUseId, outcome)
      opts.onFinish?.(outcome)
      return
    }
    const parsed = tool?.inputSchema.safeParse(call.input)
    if (!tool || !parsed?.success || ctx.signal.aborted) {
      const content = ctx.signal.aborted ? '已中止' : !parsed ? `未知工具: ${name}` : `工具输入校验失败: ${parsed.error?.message}`
      const outcome = { toolUseId, name, result: { content, isError: true } }
      outcomes.set(toolUseId, outcome)
      opts.onFinish?.(outcome)
      return
    }

    const startedAt = Date.now()
    opts.onStart?.(call, startedAt)
    const start = performance.now()
    let result: ToolResult
    try {
      result = normalizeToolResult(await tool.execute(parsed.data, {
        ...ctx, toolUseId,
        alreadyApproved: call.alreadyApproved,
        previewOutput: opts.onPreview ? snapshot => opts.onPreview!(toolUseId, snapshot) : ctx.previewOutput,
      }))
    } catch (err) {
      const msg = err instanceof Error ? err.message : String(err)
      result = { content: `工具执行异常: ${msg}`, isError: true }
    }
    const outcome = { toolUseId, name, result }
    outcomes.set(toolUseId, outcome)
    opts.onFinish?.(outcome, { startedAt, finishedAt: Date.now(), durationMs: Math.round(performance.now() - start) })
  }

  const stages = planStages(calls, toolMap, writeSerial)

  for (const stage of stages) {
    if (stage.kind === 'read_batch') {
      await runWithConcurrency(stage.calls, maxConcurrency, execOne)
    } else {
      await execOne(stage.call)
    }
  }

  // 按输入顺序返回
  return calls.map(c => {
    const o = outcomes.get(c.toolUseId)
    if (o) return o
    return {
      toolUseId: c.toolUseId,
      name: c.name,
      result: { content: '未执行', isError: true },
    }
  })
}
