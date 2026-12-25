/**
 * OpenAI 兼容模型客户端 —— 把 OpenAI Chat Completions 的 SSE 流转换成
 * Mutark 统一的 ModelStreamEvent 流原语。
 *
 * 适用：OpenAI 官方、DeepSeek、Kimi、GLM、本地 Ollama/vLLM 等任何兼容
 * POST /chat/completions（stream:true）的端点。
 *
 * 内部 IR 是 Anthropic Messages 形状，这里负责双向转换：
 *   - 请求：system + ChatMessage[] → OpenAI messages（含 tool_calls / tool 角色）
 *   - 响应：SSE delta/tool_calls/usage → ModelStreamEvent
 */

import type { ChatMessage, ContentBlock, ModelClient, ModelRequest, ModelStreamEvent } from './types.js'
import { resolveChatEndpoint } from './urlUtils.js'
import { getAiRequestTimeoutMs } from '../persist/runtimeSettings.js'

export interface OpenAiCompatClientOptions {
  apiKey: string
  baseURL?: string
}

interface OpenAiToolCallDelta {
  index?: number
  id?: string
  function?: { name?: string; arguments?: string }
}

interface OpenAiStreamChunk {
  error?: { message?: string; type?: string; code?: string | number } | string
  choices?: Array<{
    delta?: {
      role?: string
      content?: string | null
      reasoning_content?: string | null
      reasoning?: string | null
      tool_calls?: OpenAiToolCallDelta[]
    }
    finish_reason?: string | null
  }>
  usage?: { prompt_tokens?: number; completion_tokens?: number }
}

/** IR 消息 → OpenAI messages（导出供单测） */
export function _toOpenAiMessages(req: ModelRequest): Array<Record<string, unknown>> {
  const out: Array<Record<string, unknown>> = []
  if (req.system) out.push({ role: 'system', content: req.system })

  for (const m of req.messages) out.push(..._convertMessage(m))
  return out
}

export function _convertMessage(m: ChatMessage): Array<Record<string, unknown>> {
  if (m.role === 'assistant') {
    const text = m.content.filter((b): b is Extract<ContentBlock, { type: 'text' }> => b.type === 'text').map(b => b.text).join('')
    const toolCalls = m.content
      .filter((b): b is Extract<ContentBlock, { type: 'tool_use' }> => b.type === 'tool_use')
      .map(b => ({ id: b.id, type: 'function', function: { name: b.name, arguments: JSON.stringify(b.input ?? {}) } }))
    const msg: Record<string, unknown> = { role: 'assistant', content: text || null }
    if (toolCalls.length) msg.tool_calls = toolCalls
    return [msg]
  }

  // user：text 块合并成 content；tool_result 块转成独立的 role:tool 消息；
  // image 块转成 image_url（data URL），没有图片时保持纯字符串以兼容旧端点。
  // document（PDF）没有 OpenAI 等价形态，降级成一行文本提示，避免整条消息被丢弃。
  const texts: string[] = []
  const images: Array<Record<string, unknown>> = []
  const toolMsgs: Array<Record<string, unknown>> = []
  for (const b of m.content) {
    if (b.type === 'text') texts.push(b.text)
    else if (b.type === 'image') {
      images.push({
        type: 'image_url',
        image_url: { url: `data:${b.source.media_type};base64,${b.source.data}` },
      })
    } else if (b.type === 'document') {
      texts.push(`[已上传文档${b.title ? `：${b.title}` : ''}，该端点不支持直接解析 PDF，请按需读取其内容]`)
    } else if (b.type === 'tool_result') {
      toolMsgs.push({ role: 'tool', tool_call_id: b.tool_use_id, content: b.content })
    }
  }
  const result: Array<Record<string, unknown>> = []
  // OpenAI 兼容协议要求 role:"tool" 必须紧跟带 tool_calls 的 assistant，
  // 因此同一条混合消息内始终先推 toolMsgs，再推后续 user 文本/图片，避免中断恢复后 HTTP 400。
  result.push(...toolMsgs)
  if (texts.length || images.length) {
    const content: unknown[] = []
    if (texts.length) content.push({ type: 'text', text: texts.join('\n') })
    content.push(...images)
    result.push({ role: 'user', content: images.length ? content : texts.join('\n') })
  }
  return result.length ? result : [{ role: 'user', content: '' }]
}

export class OpenAiCompatModelClient implements ModelClient {
  constructor(private opts: OpenAiCompatClientOptions) {}

  async *stream(req: ModelRequest): AsyncGenerator<ModelStreamEvent, void, void> {
    const messageId = `msg_${crypto.randomUUID()}`
    yield { type: 'message_start', id: messageId }

    const body = {
      model: req.model,
      stream: true,
      stream_options: { include_usage: true },
      messages: _toOpenAiMessages(req),
      ...(req.temperature != null ? { temperature: req.temperature } : {}),
      ...(req.maxTokens ? { max_tokens: req.maxTokens } : {}),
      ...(() => {
        const eff = effortOf(req.model, req.reasoning)
        return eff ? { reasoning_effort: eff } : {}
      })(),
      ...(req.tools.length
        ? {
            tools: req.tools.map(t => ({
              type: 'function',
              function: { name: t.name, description: t.description, parameters: t.inputSchema },
            })),
          }
        : {}),
    }

    const endpoint = resolveChatEndpoint(this.opts.baseURL, 'openai-compat')
    const headers = {
      authorization: `Bearer ${this.opts.apiKey}`,
      'content-type': 'application/json',
    }
    const payload = JSON.stringify(body)

    const RETRY_STATUS = new Set([429, 502, 503, 504])
    const MAX_RETRIES = 3

    let res: Response | null = null
    let lastStatus = 0
    let lastText = ''
    for (let attempt = 0; attempt <= MAX_RETRIES; attempt++) {
      res = await fetch(endpoint, {
        method: 'POST',
        headers,
        body: payload,
        signal: req.signal
          ? AbortSignal.any([req.signal, AbortSignal.timeout(getAiRequestTimeoutMs())])
          : AbortSignal.timeout(getAiRequestTimeoutMs()),
      })
      if (res.ok && res.body) break
      lastStatus = res.status
      lastText = await res.text().catch(() => '')
      if (!RETRY_STATUS.has(res.status) || attempt === MAX_RETRIES) {
        throw new Error(formatHttpError(res.status, lastText))
      }
      const delayMs = parseRetryDelayMs(res.headers.get('retry-after'), lastText, attempt)
      await sleepWithSignal(delayMs, req.signal)
    }
    if (!res || !res.ok || !res.body) {
      throw new Error(formatHttpError(lastStatus, lastText))
    }

    // 逐块解析 SSE（按出现顺序动态分配 blockIndex，兼容 thinking / text / tool_calls）
    let nextBlockIndex = 0
    let thinkingIndex: number | null = null
    let textIndex: number | null = null
    const toolAcc = new Map<number | string, { id: string; name: string; args: string; blockIndex: number; started: boolean }>()
    let lastToolKey: number | string | null = null
    let usage: { inputTokens: number; outputTokens: number } = { inputTokens: 0, outputTokens: 0 }

    const decoder = new TextDecoder()
    let buffer = ''
    let finished = false
    let finishReason: string | null = null

    const processLine = (line: string): ModelStreamEvent[] => {
      const events: ModelStreamEvent[] = []
      const trimmed = line.trim()
      if (!trimmed || trimmed.startsWith(':') || !trimmed.startsWith('data:')) return events
      const data = trimmed.slice(5).trim()
      if (data === '[DONE]') {
        finished = true
        return events
      }
      let parsed: OpenAiStreamChunk
      try {
        parsed = JSON.parse(data)
      } catch {
        return events
      }
      if (parsed.error) {
        const errMsg =
          typeof parsed.error === 'string'
            ? parsed.error
            : parsed.error.message || JSON.stringify(parsed.error)
        throw new Error(`上游流式错误: ${errMsg}`)
      }

      const choice = parsed.choices?.[0]
      if (choice?.delta) {
        const d = choice.delta
        const reasoning = typeof d.reasoning_content === 'string' ? d.reasoning_content : typeof d.reasoning === 'string' ? d.reasoning : ''
        if (reasoning.length > 0) {
          if (thinkingIndex === null) {
            thinkingIndex = nextBlockIndex++
            events.push({ type: 'content_start', blockIndex: thinkingIndex, blockType: 'thinking' })
          }
          events.push({ type: 'thinking_delta', blockIndex: thinkingIndex, delta: reasoning })
        }
        if (typeof d.content === 'string' && d.content.length > 0) {
          if (textIndex === null) {
            textIndex = nextBlockIndex++
            events.push({ type: 'content_start', blockIndex: textIndex, blockType: 'text' })
          }
          events.push({ type: 'text_delta', blockIndex: textIndex, delta: d.content })
        }
        if (d.tool_calls) {
          for (const tc of d.tool_calls) {
            const key: number | string =
              typeof tc.index === 'number'
                ? tc.index
                : tc.id
                  ? `id:${tc.id}`
                  : lastToolKey !== null
                    ? lastToolKey
                    : toolAcc.size
            lastToolKey = key
            let acc = toolAcc.get(key)
            if (!acc) {
              acc = {
                id: tc.id ?? `call_${String(key)}`,
                name: '',
                args: '',
                blockIndex: nextBlockIndex++,
                started: false,
              }
              toolAcc.set(key, acc)
            }
            if (tc.id) acc.id = tc.id
            // 兼容两种工具名流式形态：增量碎片拼接 vs 累计/完整名重复下发
            const nameDelta = tc.function?.name
            if (nameDelta) {
              if (!acc.name) acc.name = nameDelta
              else if (nameDelta === acc.name) {
                /* 重复完整名，忽略 */
              } else if (nameDelta.startsWith(acc.name) && nameDelta.length > acc.name.length) {
                acc.name = nameDelta
              } else {
                acc.name += nameDelta
              }
            }
            if (!acc.started && acc.name) {
              acc.started = true
              events.push({ type: 'tool_use_start', blockIndex: acc.blockIndex, id: acc.id, name: acc.name })
            }
            if (tc.function?.arguments) {
              acc.args += tc.function.arguments
              events.push({ type: 'tool_input_delta', blockIndex: acc.blockIndex, partialJson: tc.function.arguments })
            }
          }
        }
      }
      if (parsed.usage) {
        usage = {
          inputTokens: parsed.usage.prompt_tokens ?? 0,
          outputTokens: parsed.usage.completion_tokens ?? 0,
        }
      }
      if (choice?.finish_reason) {
        finishReason = choice.finish_reason
      }
      return events
    }

    for await (const chunk of res.body as unknown as AsyncIterable<Uint8Array>) {
      buffer += decoder.decode(chunk, { stream: true })
      const lines = buffer.split('\n')
      buffer = lines.pop() ?? ''
      for (const line of lines) {
        for (const ev of processLine(line)) yield ev
        if (finished) break
      }
      if (finished) break
    }
    if (!finished && buffer.trim()) {
      for (const ev of processLine(buffer)) yield ev
    }

    // 收尾：把累积的 tool_calls 一次性 complete
    for (const acc of [...toolAcc.values()].sort((a, b) => a.blockIndex - b.blockIndex)) {
      if (!acc.started) {
        yield { type: 'tool_use_start', blockIndex: acc.blockIndex, id: acc.id, name: acc.name }
      }
      let input: Record<string, unknown> = {}
      try {
        const parsed = acc.args ? JSON.parse(acc.args) : {}
        if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) {
          input = parsed as Record<string, unknown>
        } else {
          input = {
            __parseError: true,
            __truncated: finishReason === 'length',
            __raw: acc.args.slice(0, 600),
          }
        }
      } catch {
        input = {
          __parseError: true,
          __truncated: finishReason === 'length',
          __raw: acc.args.slice(0, 600),
        }
      }
      yield { type: 'tool_use_complete', blockIndex: acc.blockIndex, id: acc.id, name: acc.name, input }
    }

    yield {
      type: 'message_complete',
      stopReason: toolAcc.size ? 'tool_use' : finishReason ?? 'end_turn',
      usage,
    }
  }
}

/**
 * 推理强度挡位 → OpenAI reasoning_effort。
 * 仅对推理模型（o1/o3/o4/gpt-5 等）传；普通模型返回 undefined。
 * 挡位 0..4 → minimal/low/medium/high/high。
 */
function effortOf(model: string, reasoning: number | undefined): 'minimal' | 'low' | 'medium' | 'high' | undefined {
  if (reasoning == null) return undefined
  const m = (model || '').toLowerCase()
  if (!/^(o1|o3|o4)|gpt-5|gpt-6|reasoner|thinking/.test(m)) return undefined
  const lvl = Math.min(4, Math.max(0, Math.round(reasoning)))
  return (['minimal', 'low', 'medium', 'high', 'high'] as const)[lvl]
}

function parseRetryDelayMs(retryAfterHeader: string | null, bodyText: string, attempt: number): number {
  const headerSec = retryAfterHeader ? Number(retryAfterHeader) : NaN
  if (Number.isFinite(headerSec) && headerSec > 0) {
    return Math.min(35_000, Math.max(1_000, Math.round(headerSec * 1000)))
  }
  try {
    const parsed = JSON.parse(bodyText) as { retry_policy?: { retry_after?: number } }
    const policySec = Number(parsed?.retry_policy?.retry_after)
    if (Number.isFinite(policySec) && policySec > 0) {
      return Math.min(35_000, Math.max(1_000, Math.round(policySec * 1000)))
    }
  } catch {
    /* ignore */
  }
  return Math.min(15_000, 2_000 * Math.pow(2, attempt))
}

function sleepWithSignal(ms: number, signal?: AbortSignal): Promise<void> {
  if (signal?.aborted) return Promise.reject(signal.reason ?? new Error('请求已取消'))
  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => {
      cleanup()
      resolve()
    }, ms)
    const onAbort = () => {
      clearTimeout(timer)
      cleanup()
      reject(signal?.reason ?? new Error('请求已取消'))
    }
    const cleanup = () => signal?.removeEventListener('abort', onAbort)
    signal?.addEventListener('abort', onAbort, { once: true })
  })
}

function formatHttpError(status: number, bodyText: string): string {
  try {
    const parsed = JSON.parse(bodyText) as {
      displayMsg?: { zh?: string; en?: string }
      error?: { message?: string }
      msg?: string
      message?: string
    }
    const friendly =
      parsed?.displayMsg?.zh ||
      parsed?.displayMsg?.en ||
      parsed?.error?.message ||
      parsed?.msg ||
      parsed?.message
    if (friendly) {
      return `OpenAI 兼容端点返回 HTTP ${status}：${friendly}`
    }
  } catch {
    /* 非 JSON 错误体，回退原文 */
  }
  return `OpenAI 兼容端点返回 HTTP ${status}: ${bodyText.slice(0, 300)}`
}
