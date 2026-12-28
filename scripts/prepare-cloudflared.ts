/**
 * 准备并校验内置 cloudflared 可执行文件 —— 参考 cc-haha desktop/scripts/prepare-cloudflared.ts
 *
 * 将官方 release（2026.10.6）按固定 SHA-256 校验后暂存到 `dist-runtime/cloudflared/`，
 * 供 `electron-builder` 随 Windows 安装包打包（extraResources），实现外出连接开箱即用。
 * 支持通过 `MUTARK_CLOUDFLARED_ARCHIVE` 环境变量传入本地已校验好的安装包/可执行文件。
 */

import { createHash } from 'node:crypto'
import { access, chmod, copyFile, mkdir, mkdtemp, readFile, rename, rm, writeFile } from 'node:fs/promises'
import { constants, existsSync } from 'node:fs'
import { tmpdir } from 'node:os'
import path from 'node:path'

export const CLOUDFLARED_VERSION = '2026.10.6'

export interface CloudflaredAsset {
  name: string
  sha256: string
  architecture: 'amd64' | 'arm64'
}

const ASSETS: Record<string, CloudflaredAsset> = {
  'x86_64-pc-windows-msvc': {
    name: 'cloudflared-windows-amd64.exe',
    sha256: 'd521b3bf68982165f0d06d76732f22d9a105ef057ff3ae4c0986f3a23190950f',
    architecture: 'amd64',
  },
  'aarch64-pc-windows-msvc': {
    name: 'cloudflared-windows-amd64.exe',
    sha256: 'd521b3bf68982165f0d06d76732f22d9a105ef057ff3ae4c0986f3a23190950f',
    architecture: 'amd64',
  },
  'x86_64-unknown-linux-gnu': {
    name: 'cloudflared-linux-amd64',
    sha256: '1d356dac769d0dbf62ebe588c4034824bbff98d5790c2f844cc99e0e2f57462d',
    architecture: 'amd64',
  },
  'aarch64-unknown-linux-gnu': {
    name: 'cloudflared-linux-arm64',
    sha256: '0ae0e179475b2c77651a718d2b376e0151f4fca5954702a84f02843a4d5fcac0',
    architecture: 'arm64',
  },
}

function defaultTriple(): string {
  if (process.platform === 'win32') return process.arch === 'arm64' ? 'aarch64-pc-windows-msvc' : 'x86_64-pc-windows-msvc'
  return process.arch === 'arm64' ? 'aarch64-unknown-linux-gnu' : 'x86_64-unknown-linux-gnu'
}

function sha256(bytes: Uint8Array): string {
  return createHash('sha256').update(bytes).digest('hex')
}

export async function prepareCloudflared(opts: {
  targetTriple?: string
  outDir?: string
  archivePath?: string
} = {}): Promise<string> {
  const triple = opts.targetTriple ?? defaultTriple()
  const asset = ASSETS[triple]
  if (!asset) throw new Error(`[prepare-cloudflared] 不支持的目标架构: ${triple}`)
  const outDir = opts.outDir ?? path.resolve(process.cwd(), 'dist-runtime', 'cloudflared')
  const suffix = triple.includes('windows') ? '.exe' : ''
  const binaryPath = path.join(outDir, `cloudflared-${triple}${suffix}`)
  const manifestPath = `${binaryPath}.json`

  if (!opts.archivePath && existsSync(binaryPath) && existsSync(manifestPath)) {
    try {
      const m = JSON.parse(await readFile(manifestPath, 'utf-8')) as Record<string, unknown>
      if (
        m.version === CLOUDFLARED_VERSION &&
        m.assetSha256 === asset.sha256 &&
        sha256(await readFile(binaryPath)) === asset.sha256
      ) {
        await access(binaryPath, process.platform === 'win32' ? constants.F_OK : constants.X_OK)
        console.log(`[prepare-cloudflared] 复用已校验的 cloudflared ${CLOUDFLARED_VERSION}: ${binaryPath}`)
        return binaryPath
      }
    } catch {
      /* 重新准备 */
    }
  }

  const tmp = await mkdtemp(path.join(tmpdir(), 'mutark-cloudflared-prep-'))
  try {
    const staged = path.join(tmp, asset.name)
    if (opts.archivePath) {
      await copyFile(path.resolve(opts.archivePath), staged)
    } else {
      const url = `https://github.com/cloudflare/cloudflared/releases/download/${CLOUDFLARED_VERSION}/${asset.name}`
      console.log(`[prepare-cloudflared] 正在下载 ${url} ...`)
      const res = await fetch(url, { redirect: 'follow', signal: AbortSignal.timeout(10 * 60_000) })
      if (!res.ok) throw new Error(`HTTP ${res.status} 下载失败: ${url}`)
      const buf = new Uint8Array(await res.arrayBuffer())
      await writeFile(staged, buf)
    }
    const actual = sha256(await readFile(staged))
    if (actual !== asset.sha256) {
      throw new Error(`[prepare-cloudflared] SHA-256 校验失败: 期望 ${asset.sha256}，实际 ${actual}`)
    }
    await mkdir(outDir, { recursive: true })
    const tmpBin = `${binaryPath}.tmp`
    const tmpMan = `${manifestPath}.tmp`
    await copyFile(staged, tmpBin)
    if (process.platform !== 'win32') await chmod(tmpBin, 0o755)
    await writeFile(
      tmpMan,
      JSON.stringify(
        {
          version: CLOUDFLARED_VERSION,
          targetTriple: triple,
          asset: asset.name,
          assetSha256: asset.sha256,
          binarySha256: actual,
        },
        null,
        2,
      ) + '\n',
    )
    await rename(tmpBin, binaryPath)
    await rename(tmpMan, manifestPath)
    console.log(`[prepare-cloudflared] 就绪: ${binaryPath} (${CLOUDFLARED_VERSION})`)
    return binaryPath
  } finally {
    await rm(tmp, { recursive: true, force: true })
  }
}

if (import.meta.main) {
  const archive = process.env.MUTARK_CLOUDFLARED_ARCHIVE
  await prepareCloudflared({ archivePath: archive })
}
