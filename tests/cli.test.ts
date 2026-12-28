import { describe, expect, test } from 'bun:test'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { isCliInvocation, parseCliArgs } from '../src/cli/args.js'
import { resolveCliProvider } from '../src/cli/providerResolver.js'
import { syncProviderCatalog } from '../src/runtime/persist/providerCatalog.js'
import { assertWindowsConsoleSubsystem, readWindowsSubsystem } from '../scripts/assert-windows-console-subsystem.js'

function makeTempDir(prefix: string): string {
  return fs.mkdtempSync(path.join(os.tmpdir(), prefix))
}

describe('CLI args & routing', () => {
  test('isCliInvocation detects --cli flag and mutark / mtk executable names', () => {
    expect(isCliInvocation(['bun', 'app', '--cli', '-p', 'hi'], 'mutark-runtime.exe')).toEqual({
      isCli: true,
      cliArgs: ['-p', 'hi'],
    })
    expect(isCliInvocation(['mutark', 'mutark', 'doctor'], 'C:\\bin\\mutark.exe')).toEqual({
      isCli: true,
      cliArgs: ['doctor'],
    })
    expect(isCliInvocation(['mtk', 'mtk', '-c'], '/usr/local/bin/mtk')).toEqual({
      isCli: true,
      cliArgs: ['-c'],
    })
    expect(isCliInvocation(['mutark-runtime.exe', 'index.ts'], 'mutark-runtime.exe')).toEqual({
      isCli: false,
      cliArgs: [],
    })
  })

  test('parseCliArgs parses chat, print, resume, subcommands, and rejects unknown flags', () => {
    expect(parseCliArgs(['--version']).kind).toBe('version')
    expect(parseCliArgs(['-h']).kind).toBe('help')

    const sub = parseCliArgs(['sessions', 'list', '--json'])
    expect(sub.kind).toBe('subcommand')
    expect(sub.subcommand).toBe('sessions')
    expect(sub.json).toBe(true)

    const pr = parseCliArgs([
      '-p',
      '--output-format',
      'stream-json',
      '--model',
      'claude-sonnet-4-5',
      '--permission-mode',
      'auto',
      '--max-turns',
      '5',
      '--no-session-persistence',
      'review',
      'this',
    ])
    expect(pr.kind).toBe('chat')
    expect(pr.print).toBe(true)
    expect(pr.outputFormat).toBe('stream-json')
    expect(pr.model).toBe('claude-sonnet-4-5')
    expect(pr.permissionMode).toBe('bypassPermissions')
    expect(pr.maxTurns).toBe(5)
    expect(pr.noSessionPersistence).toBe(true)
    expect(pr.prompt).toBe('review this')

    const res = parseCliArgs(['-r', 'abc123', '--fork-session'])
    expect(res.resume).toBe('abc123')
    expect(res.forkSession).toBe(true)

    expect(() => parseCliArgs(['--output-format', 'yaml'])).toThrow(/无效的 --output-format/)
    expect(() => parseCliArgs(['--unknown-flag'])).toThrow(/未知参数/)
  })
})

describe('resolveCliProvider (desktop catalog & env fallback)', () => {
  test('reuses desktop synced encrypted catalog provider and supports --provider / --model override', () => {
    const tmpHome = makeTempDir('mutark-cli-prov-')
    try {
      syncProviderCatalog(
        {
          defaultId: 'p-main',
          providers: [
            {
              id: 'p-main',
              name: 'MyDeepSeek',
              providerId: 'deepseek',
              apiFormat: 'anthropic',
              apiKey: 'sk-desktop-secret',
              baseURL: 'https://api.deepseek.com/anthropic',
              defaultModel: 'deepseek-chat',
            },
            {
              id: 'p-alt',
              name: 'OpenAI-Work',
              providerId: 'openai',
              apiFormat: 'openai-compat',
              apiKey: 'sk-work-secret',
              baseURL: 'https://api.openai.com/v1',
              defaultModel: 'gpt-4o',
            },
          ],
        },
        tmpHome,
      )

      const def = resolveCliProvider({ homeDir: tmpHome, env: {} })
      expect(def.source).toBe('catalog')
      expect(def.label).toBe('MyDeepSeek')
      expect(def.model).toBe('deepseek-chat')
      expect(def.provider.apiKey).toBe('sk-desktop-secret')

      const picked = resolveCliProvider({
        homeDir: tmpHome,
        env: {},
        providerSelector: 'openai-work',
        modelOverride: 'gpt-4.1',
      })
      expect(picked.label).toBe('OpenAI-Work')
      expect(picked.model).toBe('gpt-4.1')
      expect(picked.provider.apiKey).toBe('sk-work-secret')
    } finally {
      fs.rmSync(tmpHome, { recursive: true, force: true })
    }
  })

  test('falls back to environment variables when desktop catalog is empty', () => {
    const tmpHome = makeTempDir('mutark-cli-env-')
    try {
      const fromEnv = resolveCliProvider({
        homeDir: tmpHome,
        env: { ANTHROPIC_API_KEY: 'sk-ant-env', ANTHROPIC_MODEL: 'claude-3-7-sonnet' },
      })
      expect(fromEnv.source).toBe('env')
      expect(fromEnv.model).toBe('claude-3-7-sonnet')
      expect(fromEnv.provider.apiKey).toBe('sk-ant-env')

      expect(() => resolveCliProvider({ homeDir: tmpHome, env: {} })).toThrow(/尚未检测到可用/)
    } finally {
      fs.rmSync(tmpHome, { recursive: true, force: true })
    }
  })
})

describe('assertWindowsConsoleSubsystem', () => {
  function makePeHeader(subsystem: number): Uint8Array {
    const buf = new Uint8Array(256)
    const view = new DataView(buf.buffer)
    view.setUint16(0, 0x5a4d, true) // MZ
    view.setUint32(0x3c, 0x40, true) // PE offset
    view.setUint32(0x40, 0x00004550, true) // PE\0\0
    view.setUint16(0x40 + 24 + 68, subsystem, true)
    return buf
  }

  test('accepts CUI (3) and rejects GUI (2)', () => {
    const cui = makePeHeader(3)
    expect(readWindowsSubsystem(cui)).toBe(3)
    expect(() => assertWindowsConsoleSubsystem(cui, 'mutark-runtime.exe')).not.toThrow()

    const gui = makePeHeader(2)
    expect(() => assertWindowsConsoleSubsystem(gui, 'mutark-runtime.exe')).toThrow(/GUI \(2\)/)
  })
})
