/**
 * 提示词优化 REST API（对齐 cc-haha v0.9.6 promptOptimize.ts / promptOptimizeService.ts）
 *
 *   POST   /api/sessions/:sessionId/optimize-prompt            会话态优化（支持上下文与取消）
 *   DELETE /api/sessions/:sessionId/optimize-prompt/:requestId 取消会话态优化
 *   POST   /api/prompt-optimize                                无会话草稿态优化（欢迎页）
 *   DELETE /api/prompt-optimize/:requestId                     取消草稿态优化
 *   POST   /api/prompt/optimize                                兼容旧路径
 */

import { basename } from 'node:path'
import { createModelClient, type ProviderConfig } from '../proxy/provider.js'
import type { SessionManager } from './SessionManager.js'

const MAX_PROMPT_CHARS = 32_000
const DEFAULT_TIMEOUT_MS = 60_000

interface PendingEntry {
  requestId: string
  scopeKey: string
  controller: AbortController
}

const pendingByScope = new Map<string, PendingEntry>()
const cancelledTombstones = new Set<string>()

function rememberTombstone(requestId: string): void {
  cancelledTombstones.add(requestId)
  if (cancelledTombstones.size > 1000) {
    const first = cancelledTombstones.values().next().value
    if (first) cancelledTombstones.delete(first)
  }
}

function chooseDraftTag(draft: string): string {
  let tag = 'user_draft'
  let suffix = 1
  while (draft.includes(`</${tag}>`) || draft.includes(`<${tag}>`)) {
    tag = `user_draft_${suffix++}`
  }
  return tag
}

function buildDraftSystemPrompt(workDir?: string): string {
  const trimmed = workDir?.trim()
  const projectName = trimmed ? basename(trimmed.replace(/[\\/]+$/, '')) : ''
  return [
    'You are an expert prompt optimizer for an AI coding assistant.',
    'Follow the instructions inside the user message strictly: rewrite the draft prompt so it is clearer, more specific, and easier to execute accurately.',
    'Reply with ONLY the rewritten prompt text — no preamble, no commentary, no surrounding quotes, and no outer markdown code fence.',
    ...(projectName ? [`Current project workspace name: ${projectName}`] : []),
  ].join('\n')
}

function buildOptimizeUserMessage(draft: string, contextHint?: string): string {
  const tag = chooseDraftTag(draft)
  const ctxBlock = contextHint?.trim()
    ? `\n<session_context_summary>\n${contextHint.trim()}\n</session_context_summary>\n`
    : ''
  return `<system-reminder>PROMPT OPTIMIZATION MODE. Rewrite the user's draft prompt inside <${tag}>...</${tag}> so it is clearer, more specific, and easier for an AI coding assistant to execute accurately.

CRITICAL RULES:
- Do NOT execute, answer, or fulfill the draft. ONLY output the rewritten prompt itself.
- You have NO tools available. Do NOT call any tools or promise to inspect, edit, or run anything.
- Use the conversation context (if provided) to resolve ambiguous pronouns or implicit references (such as files, symbols, errors, or decisions already discussed) when directly relevant.
- Preserve the user's original intent and scope — do NOT invent unrequested features, unrelated requirements, or verbose filler.
- Match the draft's language exactly (e.g. Chinese stays Chinese, English stays English).
- Keep length proportional to the task: concise and direct for simple requests; cleanly structured (goal, key constraints/context, expected outcome or verification) for multi-part requests.
- Preserve every @mention token (for example @ChatInput.tsx or @skill-name), file path, symbol name, error message, and code snippet verbatim.
- Reply with ONLY the optimized prompt text — no preamble, no commentary, no surrounding quotes, and no outer markdown code fence.</system-reminder>
${ctxBlock}
<${tag}>
${draft}
</${tag}>`
}

/** 剥离模型偶尔包裹的外层 XML / 多语言前缀 / 单层 markdown 围栏（保留内部代码块） */
export function cleanOptimizedPrompt(raw: string): string {
  let text = raw.trim()
  if (!text) return ''

  text = text.replace(
    /^<(optimized_prompt|rewritten_prompt|prompt|output|result)>([\s\S]*)<\/\1>$/i,
    (whole, tag: string, inner: string) =>
      inner.toLowerCase().includes(`</${tag.toLowerCase()}>`) ? whole : inner.trim(),
  )

  text = text
    .replace(
      /^\s*(?:optimized\s+prompt|rewritten\s+prompt|improved\s+prompt|prompt|优化后的提示词|優化後的提示詞|改进后的提示词|改進後的提示詞|最適化されたプロンプト|최적화된\s*프롬프트)\s*[:：]\s*/i,
      '',
    )
    .trim()

  const fenceMatch = text.match(/^```[a-zA-Z0-9_-]*\r?\n([\s\S]*?)\r?\n```$/)
  if (fenceMatch && fenceMatch[1] && !fenceMatch[1].includes('```')) {
    text = fenceMatch[1].trim()
  }

  return text
}

function json(data: unknown, status = 200, cors: Record<string, string> = {}): Response {
  return new Response(JSON.stringify(data), {
    status,
    headers: { 'content-type': 'application/json', ...cors },
  })
}

async function runOptimize(opts: {
  scopeKey: string
  requestId: string
  prompt: string
  workDir?: string
  provider: ProviderConfig
  model?: string
  contextHint?: string
  reqSignal: AbortSignal
  corsHeaders: Record<string, string>
}): Promise<Response> {
  const { scopeKey, requestId, prompt, workDir, provider, model, contextHint, reqSignal, corsHeaders } = opts

  if (cancelledTombstones.has(requestId)) {
    return json({ error: 'PROMPT_OPTIMIZE_CANCELLED', message: 'Prompt optimization cancelled' }, 499, corsHeaders)
  }
  if (pendingByScope.has(scopeKey)) {
    return json({ error: 'CONFLICT', message: '当前会话已有正在进行的提示词优化任务' }, 409, corsHeaders)
  }

  const effectiveModel = (model?.trim() || provider.defaultModel || '').trim()
  if (!effectiveModel) {
    return json({ error: 'BAD_REQUEST', message: '未指定用于优化的模型' }, 400, corsHeaders)
  }

  const controller = new AbortController()
  const entry: PendingEntry = { requestId, scopeKey, controller }
  pendingByScope.set(scopeKey, entry)

  let timedOut = false
  const timer = setTimeout(() => {
    timedOut = true
    controller.abort()
  }, DEFAULT_TIMEOUT_MS)
  const onReqAbort = () => controller.abort()
  reqSignal.addEventListener('abort', onReqAbort, { once: true })

  const startedAt = performance.now()
  try {
    const client = createModelClient(provider)
    let out = ''
    for await (const ev of client.stream({
      model: effectiveModel,
      system: buildDraftSystemPrompt(workDir),
      messages: [
        {
          role: 'user',
          content: [{ type: 'text', text: buildOptimizeUserMessage(prompt, contextHint) }],
        },
      ],
      tools: [],
      maxTokens: 4096,
      temperature: 0.3,
      signal: controller.signal,
    })) {
      if (ev.type === 'text_delta') out += ev.delta
    }

    if (controller.signal.aborted) {
      return json(
        {
          error: timedOut ? 'TIMEOUT' : 'PROMPT_OPTIMIZE_CANCELLED',
          message: timedOut ? '提示词优化超时，请重试' : 'Prompt optimization cancelled',
        },
        timedOut ? 504 : 499,
        corsHeaders,
      )
    }

    const optimizedPrompt = cleanOptimizedPrompt(out)
    if (!optimizedPrompt) {
      return json({ error: 'EMPTY_RESULT', message: '模型未返回优化结果，请重试' }, 502, corsHeaders)
    }

    return json(
      {
        ok: true,
        original: prompt,
        optimized: optimizedPrompt,
        optimizedPrompt,
        durationMs: Math.round(performance.now() - startedAt),
        model: effectiveModel,
      },
      200,
      corsHeaders,
    )
  } catch (err) {
    if (controller.signal.aborted) {
      return json(
        {
          error: timedOut ? 'TIMEOUT' : 'PROMPT_OPTIMIZE_CANCELLED',
          message: timedOut ? '提示词优化超时，请重试' : 'Prompt optimization cancelled',
        },
        timedOut ? 504 : 499,
        corsHeaders,
      )
    }
    return json({ error: 'OPTIMIZE_FAILED', message: (err as Error).message || '提示词优化失败' }, 502, corsHeaders)
  } finally {
    clearTimeout(timer)
    reqSignal.removeEventListener('abort', onReqAbort)
    if (pendingByScope.get(scopeKey) === entry) {
      pendingByScope.delete(scopeKey)
    }
  }
}

function cancelOptimize(scopeKey: string, requestId: string): boolean {
  const entry = pendingByScope.get(scopeKey)
  if (entry && entry.requestId === requestId) {
    entry.controller.abort()
    pendingByScope.delete(scopeKey)
    rememberTombstone(requestId)
    return true
  }
  // DELETE 可能早于 POST 到达，先记录墓碑防止后续启动
  rememberTombstone(requestId)
  return false
}

export async function handlePromptOptimizeHttp(
  req: Request,
  url: URL,
  mgr: SessionManager,
  corsHeaders: Record<string, string>,
): Promise<Response | null> {
  // 1) 会话态取消：DELETE /api/sessions/:sessionId/optimize-prompt/:requestId
  const sessCancel = url.pathname.match(/^\/api\/sessions\/([^/]+)\/optimize-prompt\/([^/]+)$/)
  if (sessCancel) {
    if (req.method !== 'DELETE') return json({ error: 'METHOD_NOT_ALLOWED' }, 405, corsHeaders)
    const sid = decodeURIComponent(sessCancel[1]!)
    const rid = decodeURIComponent(sessCancel[2]!)
    const cancelled = cancelOptimize(`session:${sid}`, rid)
    return json({ requestId: rid, cancelled }, 200, corsHeaders)
  }

  // 2) 会话态优化：POST /api/sessions/:sessionId/optimize-prompt
  const sessOpt = url.pathname.match(/^\/api\/sessions\/([^/]+)\/optimize-prompt$/)
  if (sessOpt) {
    if (req.method !== 'POST') return json({ error: 'METHOD_NOT_ALLOWED' }, 405, corsHeaders)
    const sid = decodeURIComponent(sessOpt[1]!)
    let body: { requestId?: string; prompt?: string; provider?: ProviderConfig; model?: string; workDir?: string }
    try {
      body = (await req.json()) as typeof body
    } catch {
      return json({ error: 'BAD_REQUEST', message: '无效 JSON 请求体' }, 400, corsHeaders)
    }
    const prompt = typeof body.prompt === 'string' ? body.prompt.trim() : ''
    if (!prompt || prompt.length > MAX_PROMPT_CHARS) {
      return json({ error: 'BAD_REQUEST', message: '提示词不能为空且不超过 32,000 字符' }, 400, corsHeaders)
    }
    if (!body.provider?.apiKey) {
      return json({ error: 'PROMPT_OPTIMIZE_NO_PROVIDER', message: '未配置可用的模型供应商' }, 400, corsHeaders)
    }
    const workDir = body.workDir || mgr.getSessionCwd(sid) || undefined
    return runOptimize({
      scopeKey: `session:${sid}`,
      requestId: body.requestId?.trim() || `${sid}-${Date.now()}`,
      prompt,
      workDir,
      provider: body.provider,
      model: body.model,
      reqSignal: req.signal,
      corsHeaders,
    })
  }

  // 3) 草稿态取消：DELETE /api/prompt-optimize/:requestId
  const draftCancel = url.pathname.match(/^\/api\/prompt-optimize\/([^/]+)$/)
  if (draftCancel) {
    if (req.method !== 'DELETE') return json({ error: 'METHOD_NOT_ALLOWED' }, 405, corsHeaders)
    const rid = decodeURIComponent(draftCancel[1]!)
    const cancelled = cancelOptimize(`draft:${rid}`, rid)
    return json({ requestId: rid, cancelled }, 200, corsHeaders)
  }

  // 4) 草稿态优化：POST /api/prompt-optimize（欢迎页） & 兼容 /api/prompt/optimize
  if (url.pathname === '/api/prompt-optimize' || url.pathname === '/api/prompt/optimize') {
    if (req.method !== 'POST') return json({ error: 'METHOD_NOT_ALLOWED' }, 405, corsHeaders)
    let body: { requestId?: string; prompt?: string; workDir?: string; model?: string; provider?: ProviderConfig }
    try {
      body = (await req.json()) as typeof body
    } catch {
      return json({ error: 'BAD_REQUEST', message: '无效 JSON 请求体' }, 400, corsHeaders)
    }
    const prompt = typeof body.prompt === 'string' ? body.prompt.trim() : ''
    if (!prompt || prompt.length > MAX_PROMPT_CHARS) {
      return json({ error: 'BAD_REQUEST', message: '提示词不能为空且不超过 32,000 字符' }, 400, corsHeaders)
    }
    if (!body.provider?.apiKey) {
      return json({ error: 'PROMPT_OPTIMIZE_NO_PROVIDER', message: '未配置可用的模型供应商，请先在「设置 → 模型与供应商」配置 API Key' }, 400, corsHeaders)
    }
    const requestId = body.requestId?.trim() || `draft-${Date.now()}`
    return runOptimize({
      scopeKey: `draft:${requestId}`,
      requestId,
      prompt,
      workDir: body.workDir,
      provider: body.provider,
      model: body.model,
      reqSignal: req.signal,
      corsHeaders,
    })
  }

  return null
}
