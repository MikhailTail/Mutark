/**
 * 语音输入 REST API —— 对齐 cc-haha src/server/api/voice.ts
 *
 *   GET    /api/voice/catalog
 *   PUT    /api/voice/preferences
 *   GET    /api/voice/providers/:id/status
 *   POST   /api/voice/providers/:id/prepare
 *   POST   /api/voice/providers/:id/cancel
 *   DELETE /api/voice/providers/:id/assets
 *   POST   /api/voice/transcribe?provider=&language=
 */

import { isVoiceLanguage, VOICE_LIMITS, VoiceServiceError } from '../voice/types.js'
import type { VoiceService } from '../voice/service.js'

function json(data: unknown, status = 200, cors: Record<string, string> = {}): Response {
  return new Response(JSON.stringify(data), {
    status,
    headers: { 'content-type': 'application/json', ...cors },
  })
}

async function readAudioBody(req: Request): Promise<Uint8Array> {
  const max = VOICE_LIMITS.maxAudioBytes
  const declared = Number(req.headers.get('content-length'))
  if (Number.isFinite(declared) && declared > max) {
    throw new VoiceServiceError('voice/invalid-audio', `音频超出大小限制 (${max} bytes)`)
  }
  if (!req.body) throw new VoiceServiceError('voice/invalid-audio', '音频内容为空')
  const chunks: Uint8Array[] = []
  let total = 0
  const reader = req.body.getReader()
  for (;;) {
    const { done, value } = await reader.read()
    if (done) break
    total += value.byteLength
    if (total > max) {
      await reader.cancel().catch(() => {})
      throw new VoiceServiceError('voice/invalid-audio', `音频超出大小限制 (${max} bytes)`)
    }
    chunks.push(value)
  }
  const out = new Uint8Array(total)
  let offset = 0
  for (const c of chunks) {
    out.set(c, offset)
    offset += c.byteLength
  }
  return out
}

export async function handleVoiceHttp(
  req: Request,
  url: URL,
  service: VoiceService,
  corsHeaders: Record<string, string>,
): Promise<Response | null> {
  if (!url.pathname.startsWith('/api/voice/')) return null
  const segments = url.pathname.split('/').filter(Boolean) // ['api', 'voice', ...]
  const sub = segments[2]

  try {
    if (sub === 'catalog' && req.method === 'GET') {
      return json(await service.catalog(), 200, corsHeaders)
    }

    if (sub === 'preferences' && req.method === 'PUT') {
      let body: unknown
      try {
        body = await req.json()
      } catch {
        return json({ error: '无效 JSON' }, 400, corsHeaders)
      }
      return json({ preferences: await service.updatePreferences(body) }, 200, corsHeaders)
    }

    if (sub === 'providers') {
      const providerId = segments[3] ? decodeURIComponent(segments[3]) : ''
      const action = segments[4]
      if (!providerId || !action) return json({ error: '未知的语音引擎接口' }, 404, corsHeaders)
      if (action === 'status' && req.method === 'GET') return json(await service.status(providerId), 200, corsHeaders)
      if (action === 'prepare' && req.method === 'POST') return json(await service.prepare(providerId), 200, corsHeaders)
      if (action === 'cancel' && req.method === 'POST') return json(await service.cancel(providerId), 200, corsHeaders)
      if (action === 'assets' && req.method === 'DELETE') return json(await service.removeAssets(providerId), 200, corsHeaders)
      return json({ error: `未知的语音引擎操作: ${action}` }, 404, corsHeaders)
    }

    if (sub === 'transcribe' && req.method === 'POST') {
      const lang = url.searchParams.get('language') ?? undefined
      if (lang !== undefined && !isVoiceLanguage(lang)) {
        return json({ error: `不支持的语言: ${lang}` }, 400, corsHeaders)
      }
      const wav = await readAudioBody(req)
      const res = await service.transcribe(url.searchParams.get('provider') ?? undefined, wav, lang, req.signal)
      return json(res, 200, corsHeaders)
    }

    return json({ error: 'not found' }, 404, corsHeaders)
  } catch (err) {
    if (err instanceof VoiceServiceError) {
      return json(err.toBody(), err.status, corsHeaders)
    }
    return json({ error: 'voice/failed', message: (err as Error).message }, 500, corsHeaders)
  }
}
