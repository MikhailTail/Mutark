/**
 * 固定版本的 SenseVoice 本地语音识别依赖清单（对齐 cc-haha assets.ts）
 */

import type { VoiceDownloadSource, VoicePreparationStep } from './types.js'

export const SHERPA_VERSION = '1.13.8'

export type RuntimePlatform = 'darwin-arm64' | 'darwin-x64' | 'linux-x64' | 'linux-arm64' | 'win-x64'

type PinnedSource = Exclude<VoiceDownloadSource, 'auto'>

const NPM_REGISTRIES: Record<PinnedSource, string> = {
  official: 'https://registry.npmjs.org',
  mirror: 'https://registry.npmmirror.com',
}

const MODEL_REVISION = '2365baeacb507f821a0c8120fcee3d484dba7a07'
const VAD_REVISION = 'fba88cd2e921609e7675c3aaf51e0b9b295da4bc'
const MODEL_ORIGINS: Record<PinnedSource, string> = {
  official: 'https://huggingface.co',
  mirror: 'https://hf-mirror.com',
}

function originsFor(origins: Record<PinnedSource, string>, source: VoiceDownloadSource): string[] {
  return source === 'auto' ? [origins.mirror, origins.official] : [origins[source]]
}

const RUNTIME_PACKAGES: Record<'sherpa-onnx-node' | RuntimePlatform, { bytes: number; integrity: string }> = {
  'sherpa-onnx-node': {
    bytes: 11_954,
    integrity: 'MsDMBdhLFTZ1GwvcGSSQhnS7g/EA8OMH6IYysCVUOM7j8Icty9KRc0E6YT1A5fWBsZwRfKOeh88QC95aRvS8ag==',
  },
  'darwin-arm64': {
    bytes: 10_047_754,
    integrity: 'FPNgJMgnWVl/KhRTIhG3KL3A4Om63Rn4YKXc9/uHY7SzLcvqLJLc/h7UBWJwduXvv7K18t5NpxHR6XgXn4sjWw==',
  },
  'darwin-x64': {
    bytes: 11_191_481,
    integrity: '7BLRpjM6w4f9W46/nmkmq8lEKUayhebvcpslCVQ+6QN2uReYlZEMDZlSpXMjme+hUFrPfRz8P3UNq8ep/4d19g==',
  },
  'linux-x64': {
    bytes: 11_089_653,
    integrity: '6plnhjagsSeTntCgnlag86hWbs/uZE9Crms1LgOb68/1nKsIQjMd+WG519m+aPwT6TrsBOiEMzrx41t8sL5L5g==',
  },
  'linux-arm64': {
    bytes: 13_910_679,
    integrity: 'Tlg7a70b/Wge3OF8IgTHF9jhSVCsLyKQKhwc4BsJ5A+dL/SrFtGBjzuHp4XeLhiiOT7afCxX5PdSn/D4c8Lnuw==',
  },
  'win-x64': {
    bytes: 8_894_875,
    integrity: 'oZF1c9VPOKtMwn83Bboc5XSWL+76BRoyB3eUuVnCknBKxwSULZU2Foia9VHWzU+n4I12rPsP6z6H9Rp1hD9o8g==',
  },
}

export interface InstallItem {
  step: Exclude<VoicePreparationStep, 'verify'>
  kind: 'file' | 'package'
  name: string
  bytes: number
  hash: { algorithm: 'sha256' | 'sha512'; encoding: 'hex' | 'base64'; value: string }
  urls: string[]
  target: string
  marker?: string
}

export function resolveRuntimePlatform(
  platform: NodeJS.Platform = process.platform,
  arch: string = process.arch,
): RuntimePlatform | undefined {
  const key = `${platform === 'win32' ? 'win' : platform}-${arch}`
  return key in RUNTIME_PACKAGES && key !== 'sherpa-onnx-node' ? (key as RuntimePlatform) : undefined
}

function npmItem(pkg: string, bytes: number, integrity: string, source: VoiceDownloadSource, marker: string): InstallItem {
  const file = `${pkg}-${SHERPA_VERSION}.tgz`
  return {
    step: 'runtime',
    kind: 'package',
    name: file,
    bytes,
    hash: { algorithm: 'sha512', encoding: 'base64', value: integrity },
    urls: originsFor(NPM_REGISTRIES, source).map(r => `${r}/${pkg}/-/${file}`),
    target: pkg,
    marker,
  }
}

function modelItem(
  step: 'model' | 'vad',
  name: string,
  bytes: number,
  sha256: string,
  repo: string,
  rev: string,
  source: VoiceDownloadSource,
): InstallItem {
  return {
    step,
    kind: 'file',
    name,
    bytes,
    hash: { algorithm: 'sha256', encoding: 'hex', value: sha256 },
    urls: originsFor(MODEL_ORIGINS, source).map(o => `${o}/${repo}/resolve/${rev}/${name}`),
    target: name,
  }
}

export function installItems(platform: RuntimePlatform | undefined, source: VoiceDownloadSource = 'auto'): InstallItem[] {
  if (!platform) return []
  const nodePkg = RUNTIME_PACKAGES['sherpa-onnx-node']
  const nativePkg = RUNTIME_PACKAGES[platform]
  const repo = 'csukuangfj/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17'
  return [
    npmItem('sherpa-onnx-node', nodePkg.bytes, nodePkg.integrity, source, 'sherpa-onnx.js'),
    npmItem(`sherpa-onnx-${platform}`, nativePkg.bytes, nativePkg.integrity, source, 'sherpa-onnx.node'),
    modelItem(
      'model',
      'model.int8.onnx',
      239_233_841,
      'c71f0ce00bec95b07744e116345e33d8cbbe08cef896382cf907bf4b51a2cd51',
      repo,
      MODEL_REVISION,
      source,
    ),
    modelItem(
      'model',
      'tokens.txt',
      315_894,
      'f449eb28dc567533d7fa59be34e2abca8784f771850c78a47fb731a31429a1dc',
      repo,
      MODEL_REVISION,
      source,
    ),
    modelItem(
      'vad',
      'silero_vad.onnx',
      1_807_522,
      'a35ebf52fd3ce5f1469b2a36158dba761bc47b973ea3382b3186ca15b1f5af28',
      'csukuangfj/vad',
      VAD_REVISION,
      source,
    ),
  ]
}

export function totalDownloadBytes(items: InstallItem[]): number {
  return items.reduce((sum, it) => sum + it.bytes, 0)
}
