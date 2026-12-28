import { describe, expect, test } from 'bun:test'
import { EventEmitter } from 'node:events'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import {
  buildTerminalEnvironment,
  ElectronTerminalService,
  loadTerminalConfig,
  prepareNodePtyRuntime,
  resolveTerminalShell,
  saveTerminalConfig,
  TERMINAL_EVENT_CHANNELS,
  type TerminalPtyFactory,
  type TerminalPtyProcess,
  type TerminalWebContentsLike,
} from '../electron/services/terminal.js'
import {
  areCliShimsReady,
  ensureCliShims,
  getCliBinDir,
  pathListContains,
  prependCliBinToEnv,
  resolveCliTarget,
  updatePathList,
} from '../electron/services/cliShim.js'

function makeTempDir(prefix: string): string {
  return fs.mkdtempSync(path.join(os.tmpdir(), prefix))
}

function makeFakeWebContents() {
  const emitter = new EventEmitter()
  let destroyed = false
  const sent: Array<{ channel: string; payload: unknown }> = []
  const wc: TerminalWebContentsLike & {
    destroy: () => void
    navigate: () => void
    sent: typeof sent
  } = {
    sent,
    send(channel, payload) {
      if (destroyed) throw new Error('Object has been destroyed')
      sent.push({ channel, payload })
    },
    isDestroyed: () => destroyed,
    once(event, listener) {
      emitter.once(event, listener)
      return emitter
    },
    removeListener(event, listener) {
      emitter.removeListener(event, listener)
      return emitter
    },
    on(event, listener) {
      emitter.on(event, listener)
      return emitter
    },
    off(event, listener) {
      emitter.off(event, listener)
      return emitter
    },
    destroy() {
      destroyed = true
      emitter.emit('destroyed')
    },
    navigate() {
      emitter.emit('did-navigate')
    },
  }
  return wc
}

function makeFakePtyFactory() {
  const spawned: Array<{
    shell: string
    args: string[]
    cwd: string
    env: Record<string, string>
    writes: string[]
    resizes: Array<[number, number]>
    killed: boolean
    emitData: (data: string) => void
    emitExit: (code: number, signal?: string | null) => void
  }> = []

  const factory: TerminalPtyFactory = {
    spawn(shell, args, options) {
      let dataHandler: ((d: string) => void) | null = null
      let exitHandler: ((e: { exitCode: number; signal?: number | string | null }) => void) | null = null
      const rec = {
        shell,
        args,
        cwd: options.cwd,
        env: options.env,
        writes: [] as string[],
        resizes: [] as Array<[number, number]>,
        killed: false,
        emitData(data: string) {
          dataHandler?.(data)
        },
        emitExit(code: number, signal: string | null = null) {
          exitHandler?.({ exitCode: code, signal })
        },
      }
      spawned.push(rec)
      const pty: TerminalPtyProcess = {
        write(data) {
          rec.writes.push(data)
        },
        resize(cols, rows) {
          rec.resizes.push([cols, rows])
        },
        kill() {
          rec.killed = true
        },
        onData(fn) {
          dataHandler = fn
        },
        onExit(fn) {
          exitHandler = fn
        },
      }
      return pty
    },
  }
  return { factory, spawned }
}

describe('ElectronTerminalService', () => {
  test('spawn, requestId correlation, owner isolation, resize clamp, and did-navigate cleanup', async () => {
    const tmpHome = makeTempDir('mutark-term-home-')
    const tmpCwd = makeTempDir('mutark-term-cwd-')
    try {
      const { factory, spawned } = makeFakePtyFactory()
      const svc = new ElectronTerminalService({
        homeDir: tmpHome,
        platform: 'win32',
        env: { COMSPEC: 'cmd.exe', Path: 'C:\\Windows\\System32', MUTARK_TOKEN: 'secret-token' },
        ptyFactory: factory,
      })
      const ownerA = makeFakeWebContents()
      const ownerB = makeFakeWebContents()

      const res = await svc.spawn(
        { requestId: 'req-123', cols: 5, rows: 2, cwd: tmpCwd },
        ownerA,
      )
      expect(res.sessionId).toBe(1)
      expect(res.cwd).toBe(tmpCwd)
      expect(spawned).toHaveLength(1)
      // 敏感鉴权 token 不可泄露给终端子环境，且自动注入 ~/.mutark/bin
      expect(spawned[0]!.env.MUTARK_TOKEN).toBeUndefined()
      expect(spawned[0]!.env.TERM).toBe('xterm-256color')
      expect(pathListContains(spawned[0]!.env.Path, getCliBinDir(tmpHome), 'win32')).toBe(true)

      // 输出与退出事件携带 requestId
      spawned[0]!.emitData('hello world')
      expect(ownerA.sent[0]).toEqual({
        channel: TERMINAL_EVENT_CHANNELS.output,
        payload: { requestId: 'req-123', sessionId: 1, data: 'hello world' },
      })

      // 合法 owner 写入与 resize（下限 20x8 保护）
      svc.write(1, 'dir\r', ownerA)
      svc.resize(1, 3, 2, ownerA)
      expect(spawned[0]!.writes).toEqual(['dir\r'])
      expect(spawned[0]!.resizes).toEqual([[20, 8]])

      // 其他 WebContents 越权访问必须拒绝
      expect(() => svc.write(1, 'whoami\r', ownerB)).toThrow(/无权访问/)
      expect(() => svc.kill(1, ownerB)).toThrow(/无权访问/)

      // 渲染进程 reload (did-navigate) 自动杀死 PTY 防泄漏
      ownerA.navigate()
      expect(spawned[0]!.killed).toBe(true)
      expect(() => svc.write(1, 'after-nav', ownerA)).toThrow(/未运行/)
    } finally {
      fs.rmSync(tmpHome, { recursive: true, force: true })
      fs.rmSync(tmpCwd, { recursive: true, force: true })
    }
  })

  test('shell resolution and config persistence (Windows bashPath & startupShell)', () => {
    const tmpHome = makeTempDir('mutark-term-cfg-')
    const fakeBash = path.join(tmpHome, 'bash.exe')
    const fakeCustom = path.join(tmpHome, 'my-shell.exe')
    fs.writeFileSync(fakeBash, '')
    fs.writeFileSync(fakeCustom, '')

    try {
      const def = loadTerminalConfig(tmpHome)
      expect(def.startupShell).toBe('system')
      expect(def.fontSize).toBe(13)

      const saved = saveTerminalConfig(
        { startupShell: 'custom', customShellPath: fakeCustom, bashPath: fakeBash, fontFamily: 'MesloLGS NF', fontSize: 99 },
        { homeDir: tmpHome },
      )
      expect(saved.fontSize).toBe(32)
      expect(saved.bashPath).toBe(fakeBash)
      expect(loadTerminalConfig(tmpHome)).toEqual(saved)

      // custom shell 解析
      expect(resolveTerminalShell('win32', { COMSPEC: 'cmd.exe' }, saved, undefined).shell).toBe(fakeCustom)
      // override 为 system 且配置了 bashPath → 优先使用 bashPath
      expect(resolveTerminalShell('win32', { COMSPEC: 'cmd.exe' }, saved, 'system').shell).toBe(fakeBash)
      // override 为 cmd → 强制 cmd.exe
      expect(resolveTerminalShell('win32', { COMSPEC: 'cmd.exe' }, saved, 'cmd').shell).toBe('cmd.exe')

      // 不存在的 bashPath 应报错
      expect(() =>
        saveTerminalConfig({ bashPath: path.join(tmpHome, 'missing.exe') }, { homeDir: tmpHome }),
      ).toThrow(/不存在/)
    } finally {
      fs.rmSync(tmpHome, { recursive: true, force: true })
    }
  })

  test('prepareNodePtyRuntime validates SHA-256 manifest cache and rebuilds on tampering', () => {
    const root = makeTempDir('mutark-pty-cache-')
    const src = path.join(root, 'src-pty')
    const cache = path.join(root, 'cache-pty')
    fs.mkdirSync(src, { recursive: true })
    fs.writeFileSync(path.join(src, 'package.json'), '{"name":"node-pty"}')
    fs.writeFileSync(path.join(src, 'index.js'), 'module.exports = {}')

    try {
      prepareNodePtyRuntime(src, cache)
      expect(fs.readFileSync(path.join(cache, 'index.js'), 'utf8')).toBe('module.exports = {}')

      // 篡改缓存文件后再次 prepare 应自动重建恢复
      fs.writeFileSync(path.join(cache, 'index.js'), 'TAMPERED')
      prepareNodePtyRuntime(src, cache)
      expect(fs.readFileSync(path.join(cache, 'index.js'), 'utf8')).toBe('module.exports = {}')
    } finally {
      fs.rmSync(root, { recursive: true, force: true })
    }
  })

  test('buildTerminalEnvironment strips MUTARK_TOKEN and prepends CLI bin dir', () => {
    const tmpHome = makeTempDir('mutark-env-')
    try {
      const env = buildTerminalEnvironment(
        'cmd.exe',
        'win32',
        { Path: 'C:\\Windows;C:\\Tools', MUTARK_TOKEN: 'top-secret' },
        tmpHome,
      )
      expect(env.MUTARK_TOKEN).toBeUndefined()
      expect(env.Path?.startsWith(getCliBinDir(tmpHome))).toBe(true)
      expect(env.COLORTERM).toBe('truecolor')
    } finally {
      fs.rmSync(tmpHome, { recursive: true, force: true })
    }
  })
})

describe('cliShim (mutark & mtk)', () => {
  test('generates mutark and mtk shims for Windows packaged mode', () => {
    const tmpHome = makeTempDir('mutark-shim-')
    try {
      const target = resolveCliTarget({
        isPackaged: true,
        resourcesPath: 'C:\\Program Files\\Mutark\\resources',
        appPath: 'C:\\Program Files\\Mutark\\resources\\app.asar',
        platform: 'win32',
      })
      expect(target.mode).toBe('packaged')
      expect(target.prefixArgs).toEqual(['--cli'])

      const binDir = ensureCliShims(target, { homeDir: tmpHome, platform: 'win32' })
      expect(areCliShimsReady({ homeDir: tmpHome, platform: 'win32' })).toBe(true)

      const mutarkCmd = fs.readFileSync(path.join(binDir, 'mutark.cmd'), 'utf8')
      const mtkPs1 = fs.readFileSync(path.join(binDir, 'mtk.ps1'), 'utf8')
      const mtkSh = fs.readFileSync(path.join(binDir, 'mtk'), 'utf8')
      expect(mutarkCmd).toContain('mutark-runtime.exe')
      expect(mutarkCmd).toContain('--cli')
      expect(mtkPs1).toContain('mutark-runtime.exe')
      expect(mtkSh).toContain('/c/Program Files/Mutark/resources/mutark-runtime.exe')
    } finally {
      fs.rmSync(tmpHome, { recursive: true, force: true })
    }
  })

  test('prependCliBinToEnv and updatePathList deduplicate case-insensitively on Windows', () => {
    const dir = 'C:\\Users\\Alice\\.mutark\\bin'
    const env = prependCliBinToEnv({ Path: 'C:\\Windows;c:\\users\\alice\\.mutark\\bin\\;C:\\Tools' }, dir, 'win32')
    expect(env.Path).toBe('C:\\Users\\Alice\\.mutark\\bin;C:\\Windows;C:\\Tools')

    const added = updatePathList('C:\\Windows;C:\\Tools', dir, 'add', 'win32')
    expect(added).toBe('C:\\Windows;C:\\Tools;C:\\Users\\Alice\\.mutark\\bin')
    const removed = updatePathList(added, dir.toLowerCase(), 'remove', 'win32')
    expect(removed).toBe('C:\\Windows;C:\\Tools')
  })
})
