/**
 * 语音输入（Voice Input / Dictation）共享契约 —— 对齐 cc-haha src/server/services/voice/types.ts
 */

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
  /** 自定义模型安装目录（留空则使用默认 ~/.mutark/voice/sensevoice） */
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

export type VoiceErrorCode =
  | 'voice/invalid-audio'
  | 'voice/invalid-path'
  | 'voice/not-ready'
  | 'voice/failed'
  | 'voice/unknown-provider'

export class VoiceServiceError extends Error {
  readonly code: VoiceErrorCode
  readonly status: number

  constructor(code: VoiceErrorCode, message: string, status?: number) {
    super(message)
    this.name = 'VoiceServiceError'
    this.code = code
    this.status =
      status ??
      (code === 'voice/unknown-provider'
        ? 404
        : code === 'voice/not-ready'
          ? 409
          : code === 'voice/invalid-audio' || code === 'voice/invalid-path'
            ? 400
            : 500)
  }

  toBody() {
    return { error: this.code, message: this.message }
  }
}

export const VOICE_LIMITS: VoiceLimits = {
  maxAudioSeconds: 120,
  maxAudioBytes: 4 * 1024 * 1024,
}

export const SENSEVOICE_PROVIDER_ID = 'sensevoice-local'

export const DEFAULT_VOICE_PREFERENCES: VoicePreferences = {
  enabled: true,
  providerId: SENSEVOICE_PROVIDER_ID,
  language: 'auto',
  downloadSource: 'auto',
}

export const VOICE_LANGUAGES: readonly VoiceLanguage[] = ['auto', 'zh', 'en', 'ja', 'ko', 'yue']

export function isVoiceLanguage(v: unknown): v is VoiceLanguage {
  return typeof v === 'string' && (VOICE_LANGUAGES as readonly string[]).includes(v)
}

export function isVoiceDownloadSource(v: unknown): v is VoiceDownloadSource {
  return v === 'auto' || v === 'official' || v === 'mirror'
}
