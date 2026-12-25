/**
 * 内部消息 IR —— 统一用 Anthropic Messages 形状作为运行时内部表示
 *
 * 参考 cc-haha 的做法：以 Anthropic Messages 为内部真相，其他协议
 * (OpenAI Chat/Responses) 通过 transform 转换进来。这样 agent loop 只需要
 * 认识一种消息格式。
 */

export type ContentBlock =
  | { type: 'text'; text: string }
  | { type: 'thinking'; thinking: string; signature?: string }
  | { type: 'redacted_thinking'; data: string }
  | { type: 'tool_use'; id: string; name: string; input: Record<string, unknown> }
  | { type: 'tool_result'; tool_use_id: string; content: string; is_error?: boolean }
  /**
   * 图片块（Anthropic Messages 形状）。目前由 AskUserQuestion 的图片回答注入，
   * 运行时仅在内存中保留（不落 jsonl）。
   */
  | { type: 'image'; source: { type: 'base64'; media_type: string; data: string } }
  /**
   * 文档块（Anthropic Messages 形状），用于用户上传的 PDF。Anthropic 原生支持；
   * OpenAI 兼容端点没有等价形态，转换时降级为文本占位（见 openaiClient）。
   */
  | { type: 'document'; source: { type: 'base64'; media_type: string; data: string }; title?: string }

export interface ChatMessage {
  role: 'user' | 'assistant'
  content: ContentBlock[]
}

export interface ToolSchema {
  name: string
  description: string
  inputSchema: Record<string, unknown>
}

export interface ModelRequest {
  model: string
  system: string
  messages: ChatMessage[]
  tools: ToolSchema[]
  maxTokens: number
  temperature?: number
  /** 推理强度挡位 0..4（低/中/高/极高/最大）；由客户端按模型能力映射为 thinking 预算 / reasoning_effort */
  reasoning?: number
  signal?: AbortSignal
}

// ---------------------------------------------------------------------------
// 流式事件 —— 模型客户端产出的统一流原语
// ---------------------------------------------------------------------------

export type ModelStreamEvent =
  | { type: 'message_start'; id: string }
  | { type: 'content_start'; blockIndex: number; blockType: 'text' | 'thinking' | 'tool_use' }
  | { type: 'text_delta'; blockIndex: number; delta: string }
  | { type: 'thinking_delta'; blockIndex: number; delta: string }
  | { type: 'signature_delta'; blockIndex: number; signature: string }
  | { type: 'redacted_thinking'; blockIndex: number; data: string }
  | { type: 'tool_use_start'; blockIndex: number; id: string; name: string }
  | { type: 'tool_input_delta'; blockIndex: number; partialJson: string }
  | { type: 'tool_use_complete'; blockIndex: number; id: string; name: string; input: Record<string, unknown> }
  | { type: 'message_complete'; stopReason: string | null; usage: StreamUsage }

export interface StreamUsage {
  inputTokens: number
  outputTokens: number
  cacheReadTokens?: number
  cacheWriteTokens?: number
}

/** 模型客户端接口：每个 provider 一个实现，对外暴露统一的 async generator */
export interface ModelClient {
  stream(req: ModelRequest): AsyncGenerator<ModelStreamEvent, void, void>
}
