/**
 * 本地 SenseVoice Small (INT8) 语音识别服务（参考 cc-haha voiceService + sensevoice provider）
 *
 * - 数据目录：~/.mutark/voice/sensevoice/
 * - 配置持久化：~/.mutark/voice-preferences.json
 * - 推理方式：按需拉起独立 Node 子进程加载 sherpa-onnx-node + silero_vad.onnx 执行离线识别
 * - 支持断点续传（.part）、官方/镜像源切换、SHA 校验与取消/删除
 */

import { spawn } from 'node:child_process'
import { createHash, randomUUID } from 'node:crypto'
import {
  createReadStream,
  createWriteStream,
  existsSync,
  mkdirSync,
  readFileSync,
  renameSync,
  rmSync,
  statSync,
  writeFileSync,
} from 'node:fs'
import { homedir, tmpdir } from 'node:os'
import { dirname, join } from 'node:path'
import { installItems, resolveRuntimePlatform, SHERPA_VERSION, totalDownloadBytes, type InstallItem } from './assets.js'
import {
  DEFAULT_VOICE_PREFERENCES,
  isVoiceDownloadSource,
  isVoiceLanguage,
  SENSEVOICE_PROVIDER_ID,
  VOICE_LIMITS,
  VOICE_LANGUAGES,
  VoiceServiceError,
  type VoiceCatalog,
  type VoiceLanguage,
  type VoicePreferences,
  type VoicePreparationState,
  type VoiceProviderInfo,
  type VoiceProviderStatus,
  type VoiceTranscript,
} from './types.js'

interface SenseVoiceLayout {
  base: string
  models: string
  downloads: string
  runtimeRoot: string
}

function voiceBaseDir(homeDir?: string): string {
  return join(homeDir ?? homedir(), '.mutark')
}

function prefsPath(homeDir?: string): string {
  return join(voiceBaseDir(homeDir), 'voice-preferences.json')
}

function defaultInstallDir(homeDir?: string): string {
  return join(voiceBaseDir(homeDir), 'voice', 'sensevoice')
}

function getLayout(homeDir?: string, customInstallDir?: string): SenseVoiceLayout {
  const base = customInstallDir?.trim() || defaultInstallDir(homeDir)
  return {
    base,
    models: join(base, 'models'),
    downloads: join(base, 'downloads'),
    runtimeRoot: join(base, 'runtime', SHERPA_VERSION),
  }
}

function itemFinalPath(layout: SenseVoiceLayout, item: InstallItem): string {
  return item.kind === 'package'
    ? join(layout.runtimeRoot, 'node_modules', item.target)
    : join(layout.models, item.target)
}

function itemProofPath(layout: SenseVoiceLayout, item: InstallItem): string {
  return item.kind === 'package'
    ? join(itemFinalPath(layout, item), item.marker!)
    : itemFinalPath(layout, item)
}

function itemDownloadPath(layout: SenseVoiceLayout, item: InstallItem): string {
  return item.kind === 'package' ? join(layout.downloads, item.name) : join(layout.models, item.target)
}

function loadPreferences(homeDir?: string): VoicePreferences {
  try {
    const raw = JSON.parse(readFileSync(prefsPath(homeDir), 'utf-8')) as Partial<VoicePreferences>
    return {
      enabled: typeof raw.enabled === 'boolean' ? raw.enabled : DEFAULT_VOICE_PREFERENCES.enabled,
      providerId: typeof raw.providerId === 'string' && raw.providerId ? raw.providerId : SENSEVOICE_PROVIDER_ID,
      language: isVoiceLanguage(raw.language) ? raw.language : DEFAULT_VOICE_PREFERENCES.language,
      downloadSource: isVoiceDownloadSource(raw.downloadSource) ? raw.downloadSource : DEFAULT_VOICE_PREFERENCES.downloadSource,
      ...(typeof raw.installDir === 'string' && raw.installDir.trim() ? { installDir: raw.installDir.trim() } : {}),
    }
  } catch {
    return { ...DEFAULT_VOICE_PREFERENCES }
  }
}

function savePreferences(prefs: VoicePreferences, homeDir?: string): void {
  const dir = voiceBaseDir(homeDir)
  if (!existsSync(dir)) mkdirSync(dir, { recursive: true })
  const target = prefsPath(homeDir)
  const tmp = `${target}.tmp`
  writeFileSync(tmp, JSON.stringify(prefs, null, 2) + '\n', 'utf-8')
  renameSync(tmp, target)
}

function verifyFileHash(filePath: string, hash: InstallItem['hash']): Promise<boolean> {
  return new Promise(resolve => {
    const hasher = createHash(hash.algorithm)
    const rs = createReadStream(filePath)
    rs.on('data', chunk => hasher.update(chunk))
    rs.on('error', () => resolve(false))
    rs.on('end', () => {
      resolve(hasher.digest(hash.encoding) === hash.value)
    })
  })
}

function extractTarball(tgzPath: string, destDir: string): Promise<void> {
  return new Promise((resolve, reject) => {
    if (!existsSync(destDir)) mkdirSync(destDir, { recursive: true })
    const proc = spawn('tar', ['-xzf', tgzPath, '-C', destDir, '--strip-components=1'], {
      stdio: ['ignore', 'ignore', 'pipe'],
      windowsHide: true,
    })
    let stderr = ''
    proc.stderr.on('data', c => { stderr += String(c) })
    proc.on('error', err => reject(new Error(`解压失败（请确认系统存在 tar 命令）：${err.message}`)))
    proc.on('close', code => {
      if (code === 0) resolve()
      else reject(new Error(stderr.trim() || `tar 退出码 ${code}`))
    })
  })
}

/** 校验并解析 16kHz 单声道 PCM16 WAV 时长 */
function inspectWavDuration(wav: Uint8Array): number {
  if (wav.byteLength < 44) throw new VoiceServiceError('voice/invalid-audio', '音频数据过短，不是有效的 WAV 文件')
  if (wav.byteLength > VOICE_LIMITS.maxAudioBytes) {
    throw new VoiceServiceError('voice/invalid-audio', `音频超出大小限制（${VOICE_LIMITS.maxAudioBytes} 字节）`)
  }
  const view = new DataView(wav.buffer, wav.byteOffset, wav.byteLength)
  const riff = String.fromCharCode(wav[0]!, wav[1]!, wav[2]!, wav[3]!)
  const wave = String.fromCharCode(wav[8]!, wav[9]!, wav[10]!, wav[11]!)
  if (riff !== 'RIFF' || wave !== 'WAVE') {
    throw new VoiceServiceError('voice/invalid-audio', '仅支持 RIFF/WAVE 格式音频')
  }
  const sampleRate = view.getUint32(24, true)
  const channels = view.getUint16(22, true)
  const bits = view.getUint16(34, true)
  if (sampleRate !== 16000 || channels !== 1 || bits !== 16) {
    throw new VoiceServiceError('voice/invalid-audio', '音频必须是 16kHz 单声道 16-bit PCM WAV')
  }
  const dataBytes = view.getUint32(40, true)
  return Math.max(0, dataBytes / 2 / sampleRate)
}

/** 在独立 Node 子进程中调用 sherpa-onnx-node 执行 SenseVoice 离线识别 */
function runSenseVoiceNode(
  layout: SenseVoiceLayout,
  wavPath: string,
  language: VoiceLanguage,
  signal: AbortSignal,
): Promise<string> {
  const script = `
const path = require('node:path');
const fs = require('node:fs');
const sherpa = require(path.join(process.env.SV_RUNTIME, 'node_modules', 'sherpa-onnx-node'));
const wavBuf = fs.readFileSync(process.env.SV_WAV);
const view = new DataView(wavBuf.buffer, wavBuf.byteOffset, wavBuf.byteLength);
let offset = 12;
let dataOffset = 44;
let dataLen = wavBuf.length - 44;
while (offset + 8 <= wavBuf.length) {
  const id = String.fromCharCode(wavBuf[offset], wavBuf[offset+1], wavBuf[offset+2], wavBuf[offset+3]);
  const sz = view.getUint32(offset + 4, true);
  if (id === 'data') { dataOffset = offset + 8; dataLen = Math.min(sz, wavBuf.length - dataOffset); break; }
  offset += 8 + sz;
}
const sampleCount = Math.floor(dataLen / 2);
const samples = new Float32Array(sampleCount);
for (let i = 0; i < sampleCount; i++) {
  samples[i] = view.getInt16(dataOffset + i * 2, true) / 32768;
}
const recognizer = new sherpa.OfflineRecognizer({
  featConfig: { sampleRate: 16000, featureDim: 80 },
  modelConfig: {
    senseVoice: {
      model: process.env.SV_MODEL,
      language: process.env.SV_LANG === 'auto' ? '' : process.env.SV_LANG,
      useInverseTextNormalization: 1,
    },
    tokens: process.env.SV_TOKENS,
    numThreads: 2,
    debug: 0,
    provider: 'cpu',
  },
});
const stream = recognizer.createStream();
stream.acceptWaveform({ sampleRate: 16000, samples });
recognizer.decode(stream);
const res = recognizer.getResult(stream);
process.stdout.write(JSON.stringify({ text: (res && res.text ? res.text : '').trim() }));
`

  return new Promise((resolve, reject) => {
    const proc = spawn('node', ['-e', script], {
      cwd: layout.base,
      env: {
        ...process.env,
        SV_RUNTIME: layout.runtimeRoot,
        SV_MODEL: join(layout.models, 'model.int8.onnx'),
        SV_TOKENS: join(layout.models, 'tokens.txt'),
        SV_WAV: wavPath,
        SV_LANG: language,
      },
      stdio: ['ignore', 'pipe', 'pipe'],
      windowsHide: true,
    })

    let stdout = ''
    let stderr = ''
    const onAbort = () => {
      try { proc.kill() } catch { /* ignore */ }
      reject(new VoiceServiceError('voice/failed', '语音识别已取消'))
    }
    signal.addEventListener('abort', onAbort, { once: true })

    proc.stdout.on('data', c => { stdout += String(c) })
    proc.stderr.on('data', c => { stderr += String(c) })
    proc.on('error', err => {
      signal.removeEventListener('abort', onAbort)
      reject(new VoiceServiceError('voice/failed', `启动本地语音识别进程失败：${err.message}`))
    })
    proc.on('close', code => {
      signal.removeEventListener('abort', onAbort)
      if (code !== 0) {
        reject(new VoiceServiceError('voice/failed', stderr.trim() || `识别进程退出异常 (code ${code})`))
        return
      }
      try {
        const parsed = JSON.parse(stdout.trim()) as { text?: string }
        resolve((parsed.text ?? '').trim())
      } catch {
        reject(new VoiceServiceError('voice/failed', '解析识别结果失败'))
      }
    })
  })
}

export class VoiceService {
  private readonly platform = resolveRuntimePlatform()
  private readonly homeDir?: string
  private prepState: VoicePreparationState | null = null
  private prepAbort: AbortController | null = null

  constructor(homeDir?: string) {
    this.homeDir = homeDir
  }

  private getProviderInfo(): VoiceProviderInfo {
    const items = installItems(this.platform)
    return {
      id: SENSEVOICE_PROVIDER_ID,
      name: 'SenseVoice Small (INT8)',
      location: 'local',
      languages: [...VOICE_LANGUAGES],
      downloadBytes: totalDownloadBytes(items),
    }
  }

  private isInstalled(layout: SenseVoiceLayout): boolean {
    const items = installItems(this.platform)
    if (items.length === 0) return false
    return items.every(it => existsSync(itemProofPath(layout, it)))
  }

  private getDiskProgress(layout: SenseVoiceLayout, items: InstallItem[]): number {
    let sum = 0
    for (const it of items) {
      if (existsSync(itemProofPath(layout, it))) {
        sum += it.bytes
      } else {
        const part = `${itemDownloadPath(layout, it)}.part`
        if (existsSync(part)) {
          try { sum += statSync(part).size } catch { /* ignore */ }
        }
      }
    }
    return sum
  }

  private getActiveLayout(): SenseVoiceLayout {
    const prefs = loadPreferences(this.homeDir)
    return getLayout(this.homeDir, prefs.installDir)
  }

  private async getPrepState(): Promise<VoicePreparationState> {
    if (!this.platform) {
      return {
        phase: 'failed',
        error: {
          reason: 'unsupported-platform',
          message: `当前平台暂不支持本地语音识别 (${process.platform}-${process.arch})`,
        },
      }
    }
    if (this.prepState && (this.prepState.phase === 'downloading' || this.prepState.phase === 'verifying')) {
      return this.prepState
    }
    const layout = this.getActiveLayout()
    if (this.isInstalled(layout)) {
      return { phase: 'ready' }
    }
    if (this.prepState && (this.prepState.phase === 'failed' || this.prepState.phase === 'cancelled')) {
      return this.prepState
    }
    const items = installItems(this.platform)
    const partial = this.getDiskProgress(layout, items)
    return partial > 0
      ? { phase: 'unprepared', completedBytes: partial, totalBytes: totalDownloadBytes(items) }
      : { phase: 'unprepared' }
  }

  private assertProvider(id?: string): void {
    if (id && id !== SENSEVOICE_PROVIDER_ID) {
      throw new VoiceServiceError('voice/unknown-provider', `未知语音识别引擎: ${id}`)
    }
  }

  async catalog(): Promise<VoiceCatalog> {
    const prefs = loadPreferences(this.homeDir)
    const layout = getLayout(this.homeDir, prefs.installDir)
    return {
      supported: !!this.platform,
      providers: [await this.status(SENSEVOICE_PROVIDER_ID)],
      preferences: prefs,
      limits: { ...VOICE_LIMITS },
      paths: {
        installDir: layout.base,
        defaultInstallDir: defaultInstallDir(this.homeDir),
        modelsDir: layout.models,
        runtimeDir: layout.runtimeRoot,
      },
    }
  }

  async updatePreferences(patch: unknown): Promise<VoicePreferences> {
    const cur = loadPreferences(this.homeDir)
    const p = (patch && typeof patch === 'object' ? patch : {}) as Partial<VoicePreferences>
    const nextInstallDir =
      typeof p.installDir === 'string'
        ? p.installDir.trim() || undefined
        : cur.installDir
    if (p.installDir !== undefined && nextInstallDir !== cur.installDir) {
      // 切换安装目录后重置旧的瞬态状态，重新扫描新目录（离线已有模型可直接变为就绪）
      this.prepState = null
    }
    const next: VoicePreferences = {
      enabled: typeof p.enabled === 'boolean' ? p.enabled : cur.enabled,
      providerId: typeof p.providerId === 'string' && p.providerId === SENSEVOICE_PROVIDER_ID ? p.providerId : cur.providerId,
      language: isVoiceLanguage(p.language) ? p.language : cur.language,
      downloadSource: isVoiceDownloadSource(p.downloadSource) ? p.downloadSource : cur.downloadSource,
      ...(nextInstallDir ? { installDir: nextInstallDir } : {}),
    }
    savePreferences(next, this.homeDir)
    return next
  }

  async status(providerId: string): Promise<VoiceProviderStatus> {
    this.assertProvider(providerId)
    return {
      info: this.getProviderInfo(),
      preparation: await this.getPrepState(),
    }
  }

  async prepare(providerId: string): Promise<VoiceProviderStatus> {
    this.assertProvider(providerId)
    if (!this.platform) {
      throw new VoiceServiceError('voice/failed', '当前平台暂不支持本地语音识别')
    }
    const layout = this.getActiveLayout()
    if (this.isInstalled(layout)) {
      this.prepState = { phase: 'ready' }
      return this.status(providerId)
    }
    if (this.prepAbort) {
      return this.status(providerId)
    }

    const prefs = loadPreferences(this.homeDir)
    const items = installItems(this.platform, prefs.downloadSource)
    const totalBytes = totalDownloadBytes(items)
    const controller = new AbortController()
    this.prepAbort = controller
    this.prepState = { phase: 'downloading', step: 'runtime', completedBytes: 0, totalBytes }

    void this.runPrepare(layout, items, totalBytes, controller.signal).finally(() => {
      if (this.prepAbort === controller) this.prepAbort = null
    })

    return this.status(providerId)
  }

  private async runPrepare(
    layout: SenseVoiceLayout,
    items: InstallItem[],
    totalBytes: number,
    signal: AbortSignal,
  ): Promise<void> {
    try {
      mkdirSync(layout.models, { recursive: true })
      mkdirSync(layout.downloads, { recursive: true })
      mkdirSync(join(layout.runtimeRoot, 'node_modules'), { recursive: true })

      let baseDone = 0
      for (const item of items) {
        if (signal.aborted) {
          this.prepState = { phase: 'cancelled' }
          return
        }
        const proof = itemProofPath(layout, item)
        if (existsSync(proof)) {
          baseDone += item.bytes
          continue
        }

        const dlPath = itemDownloadPath(layout, item)
        const partPath = `${dlPath}.part`
        let downloaded = false
        let lastErr = '下载失败'

        for (const url of item.urls) {
          if (signal.aborted) {
            this.prepState = { phase: 'cancelled' }
            return
          }
          try {
            const origin = new URL(url).origin
            const existing = existsSync(partPath) ? statSync(partPath).size : 0
            const headers: Record<string, string> = existing > 0 ? { Range: `bytes=${existing}-` } : {}
            this.prepState = {
              phase: 'downloading',
              step: item.step,
              resource: item.name,
              completedBytes: baseDone + existing,
              totalBytes,
              source: origin,
              ...(existing > 0 ? { resumedFromBytes: existing } : {}),
            }

            const res = await fetch(url, { headers, signal, redirect: 'follow' })
            if (!res.ok && res.status !== 206) {
              throw new Error(`HTTP ${res.status} ${res.statusText}`)
            }
            const append = res.status === 206 && existing > 0
            let received = append ? existing : 0
            const ws = createWriteStream(partPath, { flags: append ? 'a' : 'w' })
            const reader = res.body?.getReader()
            if (!reader) throw new Error('响应体为空')

            for (;;) {
              const { done, value } = await reader.read()
              if (done) break
              ws.write(value)
              received += value.byteLength
              this.prepState = {
                phase: 'downloading',
                step: item.step,
                resource: item.name,
                completedBytes: Math.min(totalBytes, baseDone + received),
                totalBytes,
                source: origin,
              }
            }
            await new Promise<void>((resEnd, rejEnd) => {
              ws.end(() => resEnd())
              ws.on('error', rejEnd)
            })

            this.prepState = { phase: 'verifying', step: 'verify', resource: item.name, completedBytes: baseDone + item.bytes, totalBytes }
            const ok = await verifyFileHash(partPath, item.hash)
            if (!ok) {
              rmSync(partPath, { force: true })
              throw new Error(`文件校验失败: ${item.name}`)
            }
            renameSync(partPath, dlPath)
            downloaded = true
            break
          } catch (err) {
            if (signal.aborted) {
              this.prepState = { phase: 'cancelled' }
              return
            }
            lastErr = (err as Error).message || '下载失败'
          }
        }

        if (!downloaded) {
          this.prepState = {
            phase: 'failed',
            step: item.step,
            resource: item.name,
            error: { reason: 'network', resource: item.name, message: lastErr },
          }
          return
        }

        if (item.kind === 'package') {
          await extractTarball(dlPath, itemFinalPath(layout, item))
        }
        baseDone += item.bytes
      }

      this.prepState = { phase: 'ready' }
    } catch (err) {
      this.prepState = {
        phase: 'failed',
        error: { reason: 'unknown', message: (err as Error).message || '安装失败' },
      }
    }
  }

  async cancel(providerId: string): Promise<VoiceProviderStatus> {
    this.assertProvider(providerId)
    if (this.prepAbort) {
      this.prepAbort.abort()
      this.prepAbort = null
      this.prepState = { phase: 'cancelled' }
    }
    return this.status(providerId)
  }

  async removeAssets(providerId: string): Promise<VoiceProviderStatus> {
    this.assertProvider(providerId)
    if (this.prepAbort) {
      this.prepAbort.abort()
      this.prepAbort = null
    }
    const layout = this.getActiveLayout()
    if (existsSync(layout.base)) {
      rmSync(layout.base, { recursive: true, force: true })
    }
    this.prepState = { phase: 'unprepared' }
    return this.status(providerId)
  }

  async transcribe(
    providerId: string | undefined,
    wav: Uint8Array,
    language: VoiceLanguage | undefined,
    signal: AbortSignal,
  ): Promise<VoiceTranscript> {
    this.assertProvider(providerId)
    const layout = this.getActiveLayout()
    if (!this.isInstalled(layout)) {
      throw new VoiceServiceError('voice/not-ready', '本地语音模型尚未下载，请先前往「设置 → 语音输入」下载安装。')
    }
    const audioSeconds = inspectWavDuration(wav)
    const lang = language ?? loadPreferences(this.homeDir).language
    const tmpWav = join(tmpdir(), `mutark_voice_${randomUUID()}.wav`)
    writeFileSync(tmpWav, wav)
    const t0 = performance.now()
    try {
      const text = await runSenseVoiceNode(layout, tmpWav, lang, signal)
      const inferenceSeconds = Math.max(0, (performance.now() - t0) / 1000)
      return { text, audioSeconds, inferenceSeconds }
    } finally {
      try { rmSync(tmpWav, { force: true }) } catch { /* ignore */ }
    }
  }
}
