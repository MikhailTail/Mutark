/**
 * 语音输入 REST 客户端（契约完全对齐 cc-haha desktop/src/api/voice.ts）
 */

import { getRuntimeBaseUrl, withToken } from './client'

export type VoiceLanguage = 'auto' | 'zh' | 'en' | 'ja' | 'ko' | 'yue'
export type VoiceDownloadSource = 'auto' | 'official' | 'mirror'
export type VoicePreparationPhase = 'unprepared' | 'downloading' | 'verifying' | 'ready' | 'failed' | 'cancelled'
export type VoicePreparationStep = 'runtime' | 'model' | 'vad' | 'verify'
export type VoiceFailureReason =
  | 'network'
  | 'dns'
  | 'timeout'
  | 'certificate'
  | 'http'
  | 'integrity'
  | 'storage'
  | 'unsupported-platform'
  | 'unknown'

export interface VoiceFailure {
  reason: VoiceFailureReason
  source?: string
  status?: number
  resource?: string
  message: string
}

export interface VoicePreparationState {
  phase: VoicePreparationPhase
  step?: VoicePreparationStep
  resource?: string
  completedBytes?: number
  totalBytes?: number
  resumedFromBytes?: number
  source?: string
  error?: VoiceFailure
}

export interface VoiceProviderInfo {
  id: string
  name: string
  location: 'local' | 'cloud'
  languages: VoiceLanguage[]
  downloadBytes?: number
}

export interface VoiceProviderStatus {
  info: VoiceProviderInfo
  preparation: VoicePreparationState
}

export interface VoicePreferences {
  enabled: boolean
  providerId: string
  language: VoiceLanguage
  downloadSource: VoiceDownloadSource
  installDir?: string
}

export interface VoiceLimits {
  maxAudioSeconds: number
  maxAudioBytes: number
}

export interface VoiceInstallPaths {
  installDir: string
  defaultInstallDir: string
  modelsDir: string
  runtimeDir: string
}

export interface VoiceCatalog {
  supported: boolean
  providers: VoiceProviderStatus[]
  preferences: VoicePreferences
  limits: VoiceLimits
  paths?: VoiceInstallPaths
}

export interface VoiceTranscript {
  text: string
  audioSeconds: number
  inferenceSeconds: number
}

function resolveUrl(baseUrl: string | undefined, path: string): string {
  const base = (baseUrl || getRuntimeBaseUrl()).replace(/\/+$/, '')
  return withToken(`${base}${path}`)
}

async function reqJson<T>(baseUrl: string | undefined, path: string, init?: RequestInit): Promise<T> {
  const res = await fetch(resolveUrl(baseUrl, path), init)
  const text = await res.text().catch(() => '')
  let data: any = {}
  try {
    data = text ? JSON.parse(text) : {}
  } catch {
    data = { message: text }
  }
  if (!res.ok) {
    const err = new Error(data?.message || data?.error || `HTTP ${res.status}`) as Error & { code?: string; status?: number }
    err.code = data?.error
    err.status = res.status
    throw err
  }
  return data as T
}

export const voiceApi = {
  catalog: (baseUrl?: string) => reqJson<VoiceCatalog>(baseUrl, '/api/voice/catalog'),

  updatePreferences: (patch: Partial<VoicePreferences>, baseUrl?: string) =>
    reqJson<{ preferences: VoicePreferences }>(baseUrl, '/api/voice/preferences', {
      method: 'PUT',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify(patch),
    }),

  prepare: (providerId: string, baseUrl?: string) =>
    reqJson<VoiceProviderStatus>(baseUrl, `/api/voice/providers/${encodeURIComponent(providerId)}/prepare`, {
      method: 'POST',
    }),

  cancelPrepare: (providerId: string, baseUrl?: string) =>
    reqJson<VoiceProviderStatus>(baseUrl, `/api/voice/providers/${encodeURIComponent(providerId)}/cancel`, {
      method: 'POST',
    }),

  providerStatus: (providerId: string, baseUrl?: string) =>
    reqJson<VoiceProviderStatus>(baseUrl, `/api/voice/providers/${encodeURIComponent(providerId)}/status`),

  removeAssets: (providerId: string, baseUrl?: string) =>
    reqJson<VoiceProviderStatus>(baseUrl, `/api/voice/providers/${encodeURIComponent(providerId)}/assets`, {
      method: 'DELETE',
    }),

  async transcribe(
    wav: Blob,
    options: { baseUrl?: string; providerId: string; language: VoiceLanguage; signal?: AbortSignal },
  ): Promise<VoiceTranscript> {
    const query = new URLSearchParams({ provider: options.providerId, language: options.language })
    const res = await fetch(resolveUrl(options.baseUrl, `/api/voice/transcribe?${query}`), {
      method: 'POST',
      headers: { 'content-type': 'audio/wav' },
      body: wav,
      signal: options.signal,
    })
    const text = await res.text().catch(() => '')
    let data: any = {}
    try {
      data = text ? JSON.parse(text) : {}
    } catch {
      data = { message: text }
    }
    if (!res.ok) {
      const err = new Error(data?.message || data?.error || `HTTP ${res.status}`) as Error & { code?: string; status?: number }
      err.code = data?.error
      err.status = res.status
      throw err
    }
    return data as VoiceTranscript
  },
}
