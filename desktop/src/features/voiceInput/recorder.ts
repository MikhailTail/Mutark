/**
 * 浏览器/Electron 麦克风录音器（对齐 cc-haha recorder.ts）
 */

import { encodeWav, toMono16k, VOICE_SAMPLE_RATE } from './wav'

export type VoiceRecorderErrorCode = 'unavailable' | 'permission' | 'no-device' | 'device-busy' | 'interrupted' | 'failed'

export class VoiceRecorderError extends Error {
  readonly code: VoiceRecorderErrorCode
  constructor(code: VoiceRecorderErrorCode, message?: string) {
    super(message ?? code)
    this.name = 'VoiceRecorderError'
    this.code = code
  }
}

export interface RecordingResult {
  wav: Blob
  seconds: number
}

export interface ActiveRecording {
  getLevel(): number
  stop(): Promise<RecordingResult>
  cancel(): void
}

const MIME_CANDIDATES = ['audio/webm;codecs=opus', 'audio/webm', 'audio/mp4', 'audio/ogg;codecs=opus']
const RECORDER_TIMESLICE_MS = 250
const LEVEL_GAIN = 5
const UNDECODABLE_CLICK_MS = 500

export function isVoiceCaptureSupported(): boolean {
  if (typeof window === 'undefined' || typeof navigator === 'undefined') return false
  return Boolean(
    window.isSecureContext &&
    typeof navigator.mediaDevices?.getUserMedia === 'function' &&
    typeof MediaRecorder !== 'undefined',
  )
}

function mapCaptureError(error: unknown): VoiceRecorderError {
  if (error instanceof VoiceRecorderError) return error
  const name = typeof error === 'object' && error && 'name' in error ? String((error as { name: unknown }).name) : ''
  const message = error instanceof Error ? error.message : undefined
  if (name === 'NotAllowedError' || name === 'SecurityError' || name === 'PermissionDeniedError') {
    return new VoiceRecorderError('permission', message)
  }
  if (name === 'NotFoundError' || name === 'DevicesNotFoundError') return new VoiceRecorderError('no-device', message)
  if (name === 'NotReadableError' || name === 'TrackStartError') return new VoiceRecorderError('device-busy', message)
  return new VoiceRecorderError('failed', message)
}

function stopStream(stream: MediaStream) {
  for (const track of stream.getTracks()) {
    try { track.stop() } catch { /* ignore */ }
  }
}

export async function startRecording(options: {
  maxSeconds: number
  onLimitReached?: () => void
  onInterrupted?: (error: VoiceRecorderError) => void
  signal?: AbortSignal
}): Promise<ActiveRecording> {
  if (!isVoiceCaptureSupported()) throw new VoiceRecorderError('unavailable')
  if (options.signal?.aborted) throw new DOMException('Cancelled', 'AbortError')

  let stream: MediaStream
  try {
    stream = await navigator.mediaDevices.getUserMedia({ audio: { echoCancellation: true, noiseSuppression: true } })
  } catch (err) {
    throw mapCaptureError(err)
  }
  if (options.signal?.aborted) {
    stopStream(stream)
    throw new DOMException('Cancelled', 'AbortError')
  }

  let recorder: MediaRecorder
  try {
    const mimeType = typeof MediaRecorder.isTypeSupported === 'function'
      ? MIME_CANDIDATES.find(c => MediaRecorder.isTypeSupported(c))
      : undefined
    recorder = new MediaRecorder(stream, mimeType ? { mimeType } : undefined)
  } catch (err) {
    stopStream(stream)
    throw mapCaptureError(err)
  }

  const tracks = stream.getTracks()
  const chunks: Blob[] = []
  let cancelled = false
  let released = false
  let failure: VoiceRecorderError | null = null
  let stopPromise: Promise<RecordingResult> | null = null
  let startedAt = 0
  let resolveStopped!: () => void
  const stoppedPromise = new Promise<void>(r => { resolveStopped = r })

  let audioContext: AudioContext | undefined
  let source: MediaStreamAudioSourceNode | undefined
  let analyser: AnalyserNode | undefined
  let levelBuffer: Float32Array<ArrayBuffer> | undefined

  const onData = (e: Event) => {
    const data = (e as BlobEvent).data
    if (data && data.size > 0) chunks.push(data)
  }
  const onStop = () => resolveStopped()
  const onError = () => interrupt(new VoiceRecorderError('failed', '录音设备发生错误'))
  const onEnded = () => interrupt(new VoiceRecorderError('interrupted', '麦克风意外断开'))

  const release = () => {
    if (released) return
    released = true
    clearTimeout(limitTimer)
    recorder.removeEventListener('dataavailable', onData)
    recorder.removeEventListener('stop', onStop)
    recorder.removeEventListener('error', onError)
    for (const t of tracks) t.removeEventListener('ended', onEnded)
    if (recorder.state !== 'inactive') {
      try { recorder.stop() } catch { /* ignore */ }
    }
    stopStream(stream)
    try { source?.disconnect() } catch { /* ignore */ }
    if (audioContext && audioContext.state !== 'closed') void audioContext.close().catch(() => {})
  }

  function interrupt(err: VoiceRecorderError) {
    if (released || cancelled || failure) return
    failure = err
    release()
    resolveStopped()
    options.onInterrupted?.(err)
  }

  recorder.addEventListener('dataavailable', onData)
  recorder.addEventListener('stop', onStop)
  recorder.addEventListener('error', onError)
  for (const t of tracks) t.addEventListener('ended', onEnded)

  try {
    audioContext = new AudioContext()
    source = audioContext.createMediaStreamSource(stream)
    analyser = audioContext.createAnalyser()
    analyser.fftSize = 1024
    source.connect(analyser)
    levelBuffer = new Float32Array(analyser.fftSize)
    void audioContext.resume?.()?.catch(() => {})
  } catch {
    analyser = undefined
  }

  try {
    recorder.start(RECORDER_TIMESLICE_MS)
    startedAt = Date.now()
  } catch (err) {
    release()
    throw mapCaptureError(err)
  }

  const limitTimer = setTimeout(() => {
    if (released || cancelled || failure) return
    if (recorder.state !== 'inactive') {
      try { recorder.stop() } catch { /* ignore */ }
    }
    options.onLimitReached?.()
  }, options.maxSeconds * 1000)

  const finalize = async (): Promise<RecordingResult> => {
    const elapsedMs = Date.now() - startedAt
    if (!cancelled && !failure && recorder.state !== 'inactive') {
      try { recorder.stop() } catch (err) { interrupt(mapCaptureError(err)) }
    }
    await stoppedPromise
    if (cancelled) throw new VoiceRecorderError('failed', '录音已取消')
    if (failure) throw failure
    const blob = new Blob(chunks, { type: recorder.mimeType || chunks[0]?.type || '' })
    release()

    let samples: Float32Array
    try {
      const decoder = new OfflineAudioContext(1, 1, VOICE_SAMPLE_RATE)
      const decoded = await decoder.decodeAudioData(await blob.arrayBuffer())
      samples = await toMono16k(decoded)
    } catch (err) {
      if (elapsedMs < UNDECODABLE_CLICK_MS) return { wav: encodeWav(new Float32Array(0)), seconds: 0 }
      throw new VoiceRecorderError('failed', err instanceof Error ? err.message : '音频解码失败')
    }
    const maxSamples = Math.floor(options.maxSeconds * VOICE_SAMPLE_RATE)
    if (samples.length > maxSamples) samples = samples.subarray(0, maxSamples)
    return { wav: encodeWav(samples), seconds: samples.length / VOICE_SAMPLE_RATE }
  }

  return {
    getLevel() {
      if (!analyser || !levelBuffer || released) return 0
      analyser.getFloatTimeDomainData(levelBuffer)
      let sum = 0
      for (let i = 0; i < levelBuffer.length; i += 1) sum += levelBuffer[i]! * levelBuffer[i]!
      return Math.min(1, Math.sqrt(sum / levelBuffer.length) * LEVEL_GAIN)
    },
    stop() {
      stopPromise ??= finalize()
      return stopPromise
    },
    cancel() {
      if (cancelled) return
      cancelled = true
      release()
      resolveStopped()
    },
  }
}
