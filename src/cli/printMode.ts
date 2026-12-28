/**
 * Mutark CLI 非交互单次执行模式（-p / --print）
 *
 * 支持：
 *   - 自动读取管道 stdin 并与位置提示词合并（例如 `git diff | mutark -p "审查变更"`）
 *   - `--output-format text`：纯文本输出到 stdout（适合脚本与重定向）
 *   - `--output-format json`：输出单条结构化 JSON（含 sessionId/model/text/usage/tools/durationMs）
 *   - `--output-format stream-json`：逐行 NDJSON 事件流（session/text_delta/thinking_delta/tool_use/tool_result/result）
 *   - `--no-session-persistence`：运行后删除临时会话，不污染桌面端历史列表
 */

import type {
  ContentDeltaPayload,
  MessageCompletePayload,
  MutarkEvent,
  PermissionRequestPayload,
  ToolResultPayload,
  ToolUseCompletePayload,
  TokenUsage,
} from '../runtime/shared/events.js'
import { SessionManager } from '../runtime/server/SessionManager.js'
import type { ParsedCliArgs } from './args.js'
import { resolveCliProvider } from './providerResolver.js'
import { openCliSession, resolveWorkingDir } from './sessionBridge.js'

async function readPipedStdin(): Promise<string> {
  if (process.stdin.isTTY) return ''
  const chunks: Buffer[] = []
  for await (const chunk of process.stdin) {
    chunks.push(typeof chunk === 'string' ? Buffer.from(chunk, 'utf8') : chunk)
  }
  return Buffer.concat(chunks).toString('utf8').trim()
}

export async function runPrintMode(parsed: ParsedCliArgs): Promise<number> {
  const stdinText = await readPipedStdin()
  const prompt = stdinText && parsed.prompt
    ? `${parsed.prompt}\n\n---\n${stdinText}`
    : (parsed.prompt || stdinText)

  if (!prompt) {
    process.stderr.write('错误：--print 模式需要提供提示词或通过标准输入管道传入内容。\n')
    process.stderr.write('示例：mutark -p "概括当前目录结构"\n')
    return 1
  }

  const cwd = resolveWorkingDir(parsed.cwd)
  const resolvedProvider = resolveCliProvider({
    providerSelector: parsed.provider,
    modelOverride: parsed.model,
  })
  const permissionMode =
    parsed.permissionMode ?? (parsed.dangerouslySkipPermissions ? 'bypassPermissions' : 'default')
  const manager = new SessionManager()
  let sessionId = ''
  let exitCode = 0
  const startedAt = Date.now()

  const emitNdjson = (obj: Record<string, unknown>) => {
    process.stdout.write(`${JSON.stringify(obj)}\n`)
  }

  try {
    const opened = await openCliSession({
      manager,
      cwd,
      resolvedProvider,
      permissionMode,
      continueSession: parsed.continueSession,
      resume: parsed.resume,
      forkSession: parsed.forkSession,
      systemPrompt: parsed.systemPrompt,
      appendSystemPrompt: parsed.appendSystemPrompt,
      headless: true,
    })
    sessionId = opened.sessionId
    const runner = manager.getRunner(sessionId)
    if (!runner) throw new Error('会话运行器初始化失败')

    if (parsed.outputFormat === 'stream-json') {
      emitNdjson({
        type: 'session',
        sessionId,
        cwd: opened.cwd,
        model: resolvedProvider.model,
        provider: resolvedProvider.label,
        resumed: opened.resumed,
      })
    }

    let finalText = ''
    let streamHasText = false
    let turnCount = 0
    let toolCalls = 0
    let lastError: string | null = null
    const usageTotal: TokenUsage = { inputTokens: 0, outputTokens: 0, cacheReadTokens: 0, cacheWriteTokens: 0 }

    const unsub = manager.subscribe(sessionId, (event: MutarkEvent) => {
      switch (event.type) {
        case 'content_delta': {
          const p = event.payload as ContentDeltaPayload
          if (p.blockType === 'text' && p.delta) {
            finalText += p.delta
            streamHasText = true
            if (parsed.outputFormat === 'text') {
              process.stdout.write(p.delta)
            } else if (parsed.outputFormat === 'stream-json') {
              emitNdjson({ type: 'text_delta', delta: p.delta })
            }
          } else if (p.blockType === 'thinking' && p.delta && parsed.outputFormat === 'stream-json') {
            emitNdjson({ type: 'thinking_delta', delta: p.delta })
          }
          break
        }
        case 'tool_use_complete': {
          const p = event.payload as ToolUseCompletePayload
          toolCalls += 1
          if (parsed.outputFormat === 'stream-json') {
            emitNdjson({ type: 'tool_use', toolUseId: p.toolUseId, name: p.name, input: p.input })
          }
          break
        }
        case 'tool_result': {
          const p = event.payload as ToolResultPayload
          if (parsed.outputFormat === 'stream-json') {
            emitNdjson({
              type: 'tool_result',
              toolUseId: p.toolUseId,
              isError: p.isError,
              durationMs: p.durationMs,
              content: p.content,
            })
          }
          break
        }
        case 'permission_request': {
          const p = event.payload as PermissionRequestPayload
          if (permissionMode === 'bypassPermissions') {
            runner.resolvePermission({ requestId: p.requestId, allowed: true, alwaysAllow: true })
          } else {
            runner.resolvePermission({
              requestId: p.requestId,
              allowed: false,
              denyMessage: `无头 --print 模式默认拒绝写类工具 ${p.toolName}（如需自动批准，请显式传 --permission-mode bypassPermissions）`,
            })
          }
          break
        }
        case 'ask_user_request': {
          const p = event.payload as { requestId: string }
          runner.resolveAskUser({ requestId: p.requestId, answers: [], cancelled: true })
          break
        }
        case 'plan_approval_request': {
          const p = event.payload as { requestId: string }
          runner.resolvePlanApproval({ requestId: p.requestId, approved: false, feedback: '非交互模式自动退出计划审批' })
          break
        }
        case 'message_complete': {
          const p = event.payload as MessageCompletePayload
          turnCount += 1
          if (p.usage) {
            usageTotal.inputTokens += p.usage.inputTokens ?? 0
            usageTotal.outputTokens += p.usage.outputTokens ?? 0
            usageTotal.cacheReadTokens = (usageTotal.cacheReadTokens ?? 0) + (p.usage.cacheReadTokens ?? 0)
            usageTotal.cacheWriteTokens = (usageTotal.cacheWriteTokens ?? 0) + (p.usage.cacheWriteTokens ?? 0)
          }
          if (parsed.maxTurns && turnCount >= parsed.maxTurns) {
            runner.interrupt()
          }
          break
        }
        case 'status': {
          const p = event.payload as { status?: string; detail?: string }
          if (p.status === 'failed' && p.detail) {
            lastError = p.detail
          }
          break
        }
      }
    })

    const onInterrupt = () => {
      runner.interrupt()
    }
    process.once('SIGINT', onInterrupt)

    try {
      await runner.sendUserMessage(prompt)
    } finally {
      process.off('SIGINT', onInterrupt)
      unsub()
    }

    const durationMs = Date.now() - startedAt
    if (lastError) exitCode = 1

    if (parsed.outputFormat === 'text') {
      if (streamHasText && !finalText.endsWith('\n')) {
        process.stdout.write('\n')
      }
      if (lastError) {
        process.stderr.write(`错误：${lastError}\n`)
      }
    } else if (parsed.outputFormat === 'json') {
      process.stdout.write(
        JSON.stringify(
          {
            ok: !lastError,
            sessionId: parsed.noSessionPersistence ? null : sessionId,
            cwd: opened.cwd,
            model: resolvedProvider.model,
            provider: resolvedProvider.label,
            text: finalText.trim(),
            turns: turnCount,
            toolCalls,
            durationMs,
            usage: usageTotal,
            ...(lastError ? { error: lastError } : {}),
          },
          null,
          2,
        ) + '\n',
      )
    } else if (parsed.outputFormat === 'stream-json') {
      emitNdjson({
        type: 'result',
        ok: !lastError,
        sessionId: parsed.noSessionPersistence ? null : sessionId,
        text: finalText.trim(),
        turns: turnCount,
        toolCalls,
        durationMs,
        usage: usageTotal,
        ...(lastError ? { error: lastError } : {}),
      })
    }
  } finally {
    if (parsed.noSessionPersistence && sessionId) {
      await manager.deleteSession(sessionId).catch(() => {})
    }
    await manager.shutdown().catch(() => {})
  }

  return exitCode
}
