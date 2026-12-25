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
import { StringDecoder } from 'node:string_decoder'
import {
  createReadStream,
  createWriteStream,
  existsSync,
  lstatSync,
  mkdirSync,
  readdirSync,
  readFileSync,
  renameSync,
  rmdirSync,
  rmSync,
  statSync,
  writeFileSync,
} from 'node:fs'
import { homedir, tmpdir } from 'node:os'
import { isAbsolute, join, parse, resolve } from 'node:path'
import { resolveNodeCommand, sanitizedChildEnv } from '../shared/childEnv.js'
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

function integrityManifestPath(homeDir?: string): string {
  return join(voiceBaseDir(homeDir), 'voice-integrity.json')
}

function defaultInstallDir(homeDir?: string): string {
  return join(voiceBaseDir(homeDir), 'voice', 'sensevoice')
}

function normPathForCompare(p: string): string {
  const abs = resolve(p)
  const root = parse(abs).root
  const stripped = abs === root ? abs : abs.replace(/[\\/]+$/, '')
  return process.platform === 'win32' ? stripped.toLowerCase() : stripped
}

/**
 * 校验自定义语音安装目录：
 *   - 必须为本机绝对路径，拒绝 UNC、空字节、盘符/文件系统根目录、家目录、~/.mutark 及常见系统/个人根目录；
 *   - 若已存在则必须为目录。
 */
export function validateVoiceInstallDir(rawDir: string, homeDir?: string): string {
  const trimmed = rawDir.trim()
  if (!trimmed || trimmed.includes('\0')) {
    throw new VoiceServiceError('voice/invalid-path', '安装目录不能为空或包含非法字符')
  }
  if (trimmed.startsWith('\\\\') || trimmed.startsWith('//')) {
    throw new VoiceServiceError('voice/invalid-path', '不支持将网络 UNC 路径设为语音安装目录')
  }
  if (!isAbsolute(trimmed)) {
    throw new VoiceServiceError('voice/invalid-path', '语音安装目录必须是绝对路径')
  }
  const abs = resolve(trimmed)
  const root = parse(abs).root
  if (normPathForCompare(abs) === normPathForCompare(root)) {
    throw new VoiceServiceError('voice/invalid-path', '不能将磁盘根目录设为语音安装目录，请指定专属子目录')
  }

  const effectiveHome = homeDir ?? homedir()
  const blocked = new Set<string>([
    normPathForCompare(effectiveHome),
    normPathForCompare(voiceBaseDir(homeDir)),
    normPathForCompare(join(effectiveHome, 'Desktop')),
    normPathForCompare(join(effectiveHome, 'Documents')),
    normPathForCompare(join(effectiveHome, 'Downloads')),
    normPathForCompare(join(effectiveHome, 'Pictures')),
    normPathForCompare(join(effectiveHome, 'Music')),
    normPathForCompare(join(effectiveHome, 'Videos')),
  ])
  if (process.platform === 'win32') {
    for (const sysDir of [
      process.env.SystemRoot ?? 'C:\\Windows',
      process.env.ProgramFiles ?? 'C:\\Program Files',
      process.env['ProgramFiles(x86)'] ?? 'C:\\Program Files (x86)',
      process.env.ProgramData ?? 'C:\\ProgramData',
      'C:\\Users',
      join(effectiveHome, 'AppData'),
    ]) {
      if (sysDir) blocked.add(normPathForCompare(sysDir))
    }
  } else {
    for (const sysDir of ['/bin', '/sbin', '/usr', '/etc', '/var', '/opt', '/home', '/Users', '/System', '/Applications']) {
      blocked.add(normPathForCompare(sysDir))
    }
  }

  if (blocked.has(normPathForCompare(abs))) {
    throw new VoiceServiceError('voice/invalid-path', '不能将系统目录、用户主目录或共享常用目录直接设为语音安装目录，请指定专属子目录')
  }

  if (existsSync(abs)) {
    let st: ReturnType<typeof statSync>
    try {
      st = statSync(abs)
    } catch {
      throw new VoiceServiceError('voice/invalid-path', '无法访问指定的语音安装目录')
    }
    if (!st.isDirectory()) {
      throw new VoiceServiceError('voice/invalid-path', '指定的语音安装路径不是目录')
    }
  }
  return abs
}

interface RuntimeIntegrityEntry {
  version: string
  files: Record<string, string>
  recordedAt: number
}

function loadIntegrityManifest(homeDir?: string): Record<string, RuntimeIntegrityEntry> {
  try {
    const raw = JSON.parse(readFileSync(integrityManifestPath(homeDir), 'utf-8')) as unknown
    if (raw && typeof raw === 'object' && !Array.isArray(raw)) {
      return raw as Record<string, RuntimeIntegrityEntry>
    }
  } catch {
    /* ignore missing/corrupt */
  }
  return {}
}

function saveIntegrityManifest(manifest: Record<string, RuntimeIntegrityEntry>, homeDir?: string): void {
  const dir = voiceBaseDir(homeDir)
  if (!existsSync(dir)) mkdirSync(dir, { recursive: true })
  const target = integrityManifestPath(homeDir)
  const tmp = `${target}.${randomUUID()}.tmp`
  writeFileSync(tmp, JSON.stringify(manifest, null, 2) + '\n', 'utf-8')
  renameSync(tmp, target)
}

/** 递归计算目录下全部普通文件的 SHA-256（拒绝符号链接，防止目录逃逸加载外部代码） */
function hashDirectoryFiles(rootDir: string): Record<string, string> {
  const out: Record<string, string> = {}
  const walk = (dir: string, relPrefix: string) => {
    const entries = readdirSync(dir).sort()
    for (const name of entries) {
      const abs = join(dir, name)
      const rel = relPrefix ? `${relPrefix}/${name}` : name
      const lst = lstatSync(abs)
      if (lst.isSymbolicLink()) {
        throw new VoiceServiceError('voice/failed', `语音运行时包含非法符号链接: ${rel}`)
      }
      if (lst.isDirectory()) {
        walk(abs, rel)
      } else if (lst.isFile()) {
        const digest = createHash('sha256').update(readFileSync(abs)).digest('hex')
        out[rel] = digest
      }
    }
  }
  walk(rootDir, '')
  return out
}

function recordRuntimeIntegrity(runtimeRoot: string, homeDir?: string): void {
  const nmDir = join(runtimeRoot, 'node_modules')
  if (!existsSync(nmDir)) return
  const manifest = loadIntegrityManifest(homeDir)
  manifest[normPathForCompare(runtimeRoot)] = {
    version: SHERPA_VERSION,
    files: hashDirectoryFiles(nmDir),
    recordedAt: Date.now(),
  }
  saveIntegrityManifest(manifest, homeDir)
}

function clearRuntimeIntegrity(runtimeRoot: string, homeDir?: string): void {
  const manifest = loadIntegrityManifest(homeDir)
  const key = normPathForCompare(runtimeRoot)
  if (key in manifest) {
    delete manifest[key]
    try {
      saveIntegrityManifest(manifest, homeDir)
    } catch {
      /* ignore */
    }
  }
}

function tryRmdirIfEmpty(dir: string): void {
  try {
    if (existsSync(dir)) rmdirSync(dir)
  } catch {
    /* 非空或无权限时保留，绝不强删非语音文件 */
  }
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
      env: sanitizedChildEnv(),
      stdio: ['ignore', 'ignore', 'pipe'],
      windowsHide: true,
    })
    let stderr = ''
    const stderrDecoder = new StringDecoder('utf8')
    proc.stderr.on('data', c => { stderr += Buffer.isBuffer(c) ? stderrDecoder.write(c) : String(c) })
    proc.on('error', err => reject(new Error(`解压失败（请确认系统存在 tar 命令）：${err.message}`)))
    proc.on('close', code => {
      stderr += stderrDecoder.end()
      if (code === 0) resolve()
      else reject(new Error(stderr.trim() || `tar 退出码 ${code}`))
    })
  })
}

/** 校验并解析 16kHz 单声道 PCM16 WAV 时长（遍历 RIFF chunk，兼容 LIST/INFO 等扩展头并强校验 <= 120s 上限） */
export function inspectWavDuration(wav: Uint8Array): number {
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
  let fmtFound = false
  let audioFormat = 0
  let channels = 0
  let sampleRate = 0
  let bits = 0
  let dataBytes = -1
  let offset = 12
  while (offset + 8 <= wav.byteLength) {
    const id = String.fromCharCode(wav[offset]!, wav[offset + 1]!, wav[offset + 2]!, wav[offset + 3]!)
    const size = view.getUint32(offset + 4, true)
    const bodyStart = offset + 8
    const avail = Math.max(0, wav.byteLength - bodyStart)
    const chunkLen = Math.min(size, avail)
    if (id === 'fmt ' && chunkLen >= 16) {
      fmtFound = true
      audioFormat = view.getUint16(bodyStart, true)
      channels = view.getUint16(bodyStart + 2, true)
      sampleRate = view.getUint32(bodyStart + 4, true)
      bits = view.getUint16(bodyStart + 14, true)
    } else if (id === 'data') {
      dataBytes = chunkLen
    }
    // RIFF 块按偶数字节对齐，防止 size=0 或畸形大值导致死循环
    const step = 8 + size + (size % 2)
    if (step <= 8 || offset + step <= offset) break
    offset += step
  }
  if (!fmtFound || audioFormat !== 1 || sampleRate !== 16000 || channels !== 1 || bits !== 16) {
    throw new VoiceServiceError('voice/invalid-audio', '音频必须是 16kHz 单声道 16-bit PCM WAV')
  }
  if (dataBytes < 0) {
    throw new VoiceServiceError('voice/invalid-audio', 'WAV 文件缺少 data 音频块')
  }
  const seconds = Math.max(0, dataBytes / 2 / sampleRate)
  if (seconds > VOICE_LIMITS.maxAudioSeconds) {
    throw new VoiceServiceError(
      'voice/invalid-audio',
      `音频时长 ${seconds.toFixed(1)}s 超过 ${VOICE_LIMITS.maxAudioSeconds}s 上限`,
    )
  }
  return seconds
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
    const nodeLaunch = resolveNodeCommand(
      'node',
      sanitizedChildEnv({
        SV_RUNTIME: layout.runtimeRoot,
        SV_MODEL: join(layout.models, 'model.int8.onnx'),
        SV_TOKENS: join(layout.models, 'tokens.txt'),
        SV_WAV: wavPath,
        SV_LANG: language,
      }),
    )
    const proc = spawn(nodeLaunch.command, ['-e', script], {
      cwd: layout.base,
      env: nodeLaunch.env,
      stdio: ['ignore', 'pipe', 'pipe'],
      windowsHide: true,
    })

    let stdout = ''
    let stderr = ''
    const stdoutDecoder = new StringDecoder('utf8')
    const stderrDecoder = new StringDecoder('utf8')
    const onAbort = () => {
      try { proc.kill() } catch { /* ignore */ }
      reject(new VoiceServiceError('voice/failed', '语音识别已取消'))
    }
    signal.addEventListener('abort', onAbort, { once: true })

    proc.stdout.on('data', c => { stdout += Buffer.isBuffer(c) ? stdoutDecoder.write(c) : String(c) })
    proc.stderr.on('data', c => { stderr += Buffer.isBuffer(c) ? stderrDecoder.write(c) : String(c) })
    proc.on('error', err => {
      signal.removeEventListener('abort', onAbort)
      reject(new VoiceServiceError('voice/failed', `启动本地语音识别进程失败：${err.message}`))
    })
    proc.on('close', code => {
      signal.removeEventListener('abort', onAbort)
      stdout += stdoutDecoder.end()
      stderr += stderrDecoder.end()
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
        ? p.installDir.trim()
          ? validateVoiceInstallDir(p.installDir, this.homeDir)
          : undefined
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
            let existing = existsSync(partPath) ? statSync(partPath).size : 0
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

            let res = await fetch(url, { headers, signal, redirect: 'follow' })
            // HTTP 416（Range Not Satisfiable）：说明损坏/过长的 .part 无法续传，删除后自动重下
            if (res.status === 416 && existing > 0) {
              try { await res.body?.cancel() } catch { /* ignore */ }
              try { rmSync(partPath, { force: true }) } catch { /* ignore */ }
              existing = 0
              res = await fetch(url, { signal, redirect: 'follow' })
            }
            if (!res.ok && res.status !== 206) {
              try { await res.body?.cancel() } catch { /* ignore */ }
              throw new Error(`HTTP ${res.status} ${res.statusText}`)
            }
            const append = res.status === 206 && existing > 0
            let received = append ? existing : 0
            const ws = createWriteStream(partPath, { flags: append ? 'a' : 'w' })
            const reader = res.body?.getReader()
            if (!reader) {
              ws.destroy()
              throw new Error('响应体为空')
            }

            let completedWrite = false
            try {
              for (;;) {
                const { done, value } = await reader.read()
                if (done) break
                if (!value) continue
                if (!ws.write(value)) {
                  await new Promise<void>((resDrain, rejDrain) => {
                    const onDrain = () => {
                      ws.off('error', onErr)
                      resDrain()
                    }
                    const onErr = (e: Error) => {
                      ws.off('drain', onDrain)
                      rejDrain(e)
                    }
                    ws.once('drain', onDrain)
                    ws.once('error', onErr)
                  })
                }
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
                const onErr = (e: Error) => rejEnd(e)
                ws.once('error', onErr)
                ws.end(() => {
                  ws.off('error', onErr)
                  resEnd()
                })
              })
              completedWrite = true
            } finally {
              try { reader.releaseLock() } catch { /* ignore */ }
              if (!completedWrite) {
                // 断网或取消时强制销毁 WriteStream，释放 Windows 文件句柄避免锁死 .part
                await new Promise<void>(resolve => {
                  ws.once('close', () => resolve())
                  ws.destroy()
                  setTimeout(resolve, 200)
                })
              }
            }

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

      recordRuntimeIntegrity(layout.runtimeRoot, this.homeDir)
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

  /**
   * 仅删除 Mutark 自身管理的语音模型、下载包与版本化运行时目录，
   * 绝不对用户自定义的 layout.base 执行整目录递归删除，避免误删同目录其他文件。
   */
  async removeAssets(providerId: string): Promise<VoiceProviderStatus> {
    this.assertProvider(providerId)
    if (this.prepAbort) {
      this.prepAbort.abort()
      this.prepAbort = null
    }
    const layout = this.getActiveLayout()
    const items = installItems(this.platform)
    for (const item of items) {
      const dl = itemDownloadPath(layout, item)
      for (const target of [dl, `${dl}.part`]) {
        if (existsSync(target)) rmSync(target, { force: true })
      }
      if (item.kind === 'file') {
        const finalPath = itemFinalPath(layout, item)
        for (const target of [finalPath, `${finalPath}.part`]) {
          if (existsSync(target)) rmSync(target, { force: true })
        }
      }
    }
    if (existsSync(layout.runtimeRoot)) {
      rmSync(layout.runtimeRoot, { recursive: true, force: true })
    }
    clearRuntimeIntegrity(layout.runtimeRoot, this.homeDir)
    // 仅在子目录已完全清空时移除空目录；非空目录（含用户自有文件）完整保留
    tryRmdirIfEmpty(layout.models)
    tryRmdirIfEmpty(layout.downloads)
    tryRmdirIfEmpty(join(layout.base, 'runtime'))
    if (normPathForCompare(layout.base) === normPathForCompare(defaultInstallDir(this.homeDir))) {
      tryRmdirIfEmpty(layout.base)
    }
    this.prepState = { phase: 'unprepared' }
    return this.status(providerId)
  }

  /** 在 Node require 加载 sherpa-onnx-node 前校验运行时文件完整性，阻断篡改/外部目录代码注入 */
  private async verifyRuntimeIntegrity(layout: SenseVoiceLayout): Promise<void> {
    const nmDir = join(layout.runtimeRoot, 'node_modules')
    if (!existsSync(nmDir)) {
      throw new VoiceServiceError('voice/not-ready', '本地语音运行时缺失，请重新下载安装。')
    }
    const key = normPathForCompare(layout.runtimeRoot)
    const manifest = loadIntegrityManifest(this.homeDir)
    const entry = manifest[key]
    if (entry && entry.version === SHERPA_VERSION) {
      const current = hashDirectoryFiles(nmDir)
      const expectedKeys = Object.keys(entry.files)
      const currentKeys = Object.keys(current)
      if (
        expectedKeys.length === currentKeys.length &&
        expectedKeys.every(k => current[k] === entry.files[k])
      ) {
        return
      }
      throw new VoiceServiceError(
        'voice/failed',
        '本地语音运行时文件与安装记录不一致（可能已被修改），请前往「设置 → 语音输入」重新安装。',
      )
    }

    // 兼容历史已安装目录或离线拷入目录：仅当所有固定版本 .tgz 包通过 SHA-512 校验时，重新受控解压并建档
    const pkgItems = installItems(this.platform).filter(it => it.kind === 'package')
    if (pkgItems.length === 0) {
      throw new VoiceServiceError('voice/failed', '当前平台不支持本地语音识别')
    }
    for (const item of pkgItems) {
      const dlPath = itemDownloadPath(layout, item)
      if (!existsSync(dlPath) || !(await verifyFileHash(dlPath, item.hash))) {
        throw new VoiceServiceError(
          'voice/failed',
          '本地语音运行时未通过完整性校验（缺少已校验安装包），请前往「设置 → 语音输入」重新下载安装。',
        )
      }
    }
    rmSync(layout.runtimeRoot, { recursive: true, force: true })
    mkdirSync(nmDir, { recursive: true })
    for (const item of pkgItems) {
      await extractTarball(itemDownloadPath(layout, item), itemFinalPath(layout, item))
    }
    recordRuntimeIntegrity(layout.runtimeRoot, this.homeDir)
  }

  async transcribe(
    providerId: string | undefined,
    wav: Uint8Array,
    language: VoiceLanguage | undefined,
    signal: AbortSignal,
  ): Promise<VoiceTranscript> {
    this.assertProvider(providerId)
    const prefs = loadPreferences(this.homeDir)
    if (prefs.installDir) {
      validateVoiceInstallDir(prefs.installDir, this.homeDir)
    }
    const layout = getLayout(this.homeDir, prefs.installDir)
    if (!this.isInstalled(layout)) {
      throw new VoiceServiceError('voice/not-ready', '本地语音模型尚未下载，请先前往「设置 → 语音输入」下载安装。')
    }
    await this.verifyRuntimeIntegrity(layout)
    const audioSeconds = inspectWavDuration(wav)
    const lang = language ?? prefs.language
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
