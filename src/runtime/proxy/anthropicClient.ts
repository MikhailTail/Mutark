/**
 * Anthropic 模型客户端 —— 内部 IR 的参考实现
 *
 * 使用 @anthropic-ai/sdk 的流式接口，把 SDK 的原始事件转换成 Mutark 统一的
 * ModelStreamEvent 流原语。其他 provider（OpenAI 等）后续实现同样的接口。
 */

import Anthropic from '@anthropic-ai/sdk'
import type { ChatMessage, ModelClient, ModelRequest, ModelStreamEvent, StreamUsage } from './types.js'
import { getAiRequestTimeoutMs } from '../persist/runtimeSettings.js'

/**
 * 清洗历史消息以适配 Anthropic Messages API：
 *   - 剔除跨供应商热切后遗留的无签名 thinking 块（Anthropic 强制校验 thinking.signature，缺失报 400）
 *   - 完整保留带签名的 thinking 与 redacted_thinking 块
 */
export function sanitizeMessagesForAnthropic(messages: ChatMessage[]): Anthropic.MessageParam[] {
  const out: Anthropic.MessageParam[] = []
  for (const m of messages) {
    if (m.role !== 'assistant') {
      out.push(m as Anthropic.MessageParam)
      continue
    }
    const filtered = m.content.filter(b => {
      if (b.type === 'thinking') return typeof b.signature === 'string' && b.signature.length > 0
      return true
    })
    if (filtered.length > 0) {
      out.push({ role: 'assistant', content: filtered } as Anthropic.MessageParam)
    } else if (m.content.length > 0) {
      // 保留占位文本避免破坏严格 user/assistant 交替顺序
      out.push({
        role: 'assistant',
        content: [{ type: 'text', text: '(reasoning omitted across provider switch)' }],
      })
    }
  }
  return out
}

export interface AnthropicClientOptions {
  apiKey: string
  baseURL?: string
}

export class AnthropicModelClient implements ModelClient {
  private client: Anthropic

  constructor(opts: AnthropicClientOptions) {
    this.client = new Anthropic({
      apiKey: opts.apiKey,
      baseURL: opts.baseURL,
    })
  }

  async *stream(req: ModelRequest): AsyncGenerator<ModelStreamEvent, void, void> {
    const messageId = `msg_${crypto.randomUUID()}`

    yield { type: 'message_start', id: messageId }

    // Anthropic Messages API 要求必填 max_tokens；0 表示“不限”，使用协议宽松上限 64000
    let maxTokens = req.maxTokens > 0 ? req.maxTokens : 64000
    // 推理强度 → Anthropic extended thinking（仅支持 thinking 的模型）
    const thinking = thinkingConfig(req.model, req.reasoning, maxTokens)
    if (thinking) {
      // budget_tokens 必须小于 max_tokens；不够则抬高输出上限
      maxTokens = Math.max(maxTokens, thinking.budget_tokens + 4096)
    }

    const stream = await this.client.messages.create(
      {
        model: req.model,
        system: req.system,
        messages: sanitizeMessagesForAnthropic(req.messages),
        tools: req.tools.map(t => ({
          name: t.name,
          description: t.description,
          input_schema: t.inputSchema as Anthropic.Tool.InputSchema,
        })),
        max_tokens: maxTokens,
        // thinking 开启时不能同时设 temperature，否则报错
        ...(thinking ? {} : { temperature: req.temperature }),
        ...(thinking ? { thinking } : {}),
        stream: true,
      },
      {
        signal: req.signal
          ? AbortSignal.any([req.signal, AbortSignal.timeout(getAiRequestTimeoutMs())])
          : AbortSignal.timeout(getAiRequestTimeoutMs()),
      },
    )

    // 累积每个块的 tool_use 输入 JSON 片段
    const toolJsonAcc = new Map<number, string>()
    const toolMeta = new Map<number, { id: string; name: string }>()
    let usage: StreamUsage = { inputTokens: 0, outputTokens: 0 }

    for await (const event of stream) {
      switch (event.type) {
        case 'message_start': {
          const u = event.message.usage
          usage = {
            inputTokens: u.input_tokens,
            outputTokens: u.output_tokens,
            cacheReadTokens: (u as any).cache_read_input_tokens,
            cacheWriteTokens: (u as any).cache_creation_input_tokens,
          }
          break
        }
        case 'content_block_start': {
          const block = event.content_block as unknown as Record<string, unknown>
          const idx = event.index
          if (block.type === 'text') {
            yield { type: 'content_start', blockIndex: idx, blockType: 'text' }
          } else if (block.type === 'thinking') {
            yield { type: 'content_start', blockIndex: idx, blockType: 'thinking' }
          } else if (block.type === 'redacted_thinking') {
            yield { type: 'redacted_thinking', blockIndex: idx, data: (block as { data?: string }).data ?? '' }
          } else if (block.type === 'tool_use') {
            const id = String(block.id ?? '')
            const name = String(block.name ?? '')
            toolMeta.set(idx, { id, name })
            toolJsonAcc.set(idx, '')
            yield { type: 'tool_use_start', blockIndex: idx, id, name }
          } else if (block.type === 'web_search_tool_result' && Array.isArray(block.content)) {
            // 若上游服务端主动返回了原生 web_search 结果块，将其来源链接优雅转成可读引用而非丢弃
            const items = (block.content as Array<Record<string, unknown>>)
              .filter(it => it.type === 'web_search_result' && typeof it.url === 'string')
              .slice(0, 6)
              .map(it => `- [${String(it.title ?? it.url)}](${String(it.url)})`)
            if (items.length > 0) {
              yield { type: 'content_start', blockIndex: idx, blockType: 'text' }
              yield { type: 'text_delta', blockIndex: idx, delta: `\n> 参考来源：\n${items.join('\n')}\n\n` }
            }
          }
          break
        }
        case 'content_block_delta': {
          const d = event.delta
          if (d.type === 'text_delta') {
            yield { type: 'text_delta', blockIndex: event.index, delta: d.text }
          } else if (d.type === 'thinking_delta') {
            yield { type: 'thinking_delta', blockIndex: event.index, delta: d.thinking }
          } else if (d.type === 'signature_delta') {
            // 保留 thinking 签名，下一轮回灌才不会 400
            yield { type: 'signature_delta', blockIndex: event.index, signature: (d as any).signature ?? '' }
          } else if (d.type === 'input_json_delta') {
            const prev = toolJsonAcc.get(event.index) ?? ''
            toolJsonAcc.set(event.index, prev + d.partial_json)
          }
          break
        }
        case 'content_block_stop': {
          const meta = toolMeta.get(event.index)
          if (meta) {
            const json = toolJsonAcc.get(event.index) ?? '{}'
            let input: Record<string, unknown> = {}
            try {
              const parsed = json.trim() ? JSON.parse(json) : {}
              if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) {
                input = parsed as Record<string, unknown>
              } else {
                input = { __parseError: true, __raw: json.slice(0, 600) }
              }
            } catch {
              input = { __parseError: true, __raw: json.slice(0, 600) }
            }
            yield {
              type: 'tool_use_complete',
              blockIndex: event.index,
              id: meta.id,
              name: meta.name,
              input,
            }
          }
          break
        }
        case 'message_delta': {
          const u: any = event.usage
          if (u) usage.outputTokens = u.output_tokens ?? usage.outputTokens
          yield {
            type: 'message_complete',
            stopReason: event.delta.stop_reason ?? null,
            usage,
          }
          break
        }
      }
    }
  }
}

/**
 * 推理强度挡位 → Anthropic thinking 配置。
 * 仅对支持 extended thinking 的 Claude 模型（3-7 及之后、4.x、5.x）启用；
 * 其它模型返回 undefined（不传 thinking）。挡位 0..4 → 思考预算 token。
 */
const THINKING_BUDGETS = [1024, 4096, 8192, 16384, 32768]
export function thinkingConfig(
  model: string,
  reasoning: number | undefined,
  maxTokens: number,
): { type: 'enabled'; budget_tokens: number } | undefined {
  if (reasoning == null) return undefined
  const m = (model || '').toLowerCase()
  // 排除不支持 extended thinking 的早期 Claude 2 / 3.0 / 3.5 系列
  if (/claude-(?:instant|2|3[-.]0|3[-.]5|3-(?:opus|sonnet|haiku))/.test(m)) return undefined
  // 支持 thinking 的系列：claude-3-7 / claude-3.7 / claude-4 / claude-5 / claude-(opus|sonnet|haiku)-4+ / fable / mythos
  const supports = /claude-(?:3[-.]7|[45](?:[-.]|$)|(?:opus|sonnet|haiku)-[45])|fable|mythos/.test(m)
  if (!supports) return undefined
  const lvl = Math.min(4, Math.max(0, Math.round(reasoning)))
  let budget = THINKING_BUDGETS[lvl]!
  // budget 必须 < max_tokens；太小则压到可用范围
  if (budget >= maxTokens) budget = Math.max(1024, maxTokens - 1024)
  return { type: 'enabled', budget_tokens: budget }
}
