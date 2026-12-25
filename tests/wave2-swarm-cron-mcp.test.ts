import { describe, expect, test } from 'bun:test'
import { existsSync, mkdirSync, mkdtempSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { SwarmWorkspaceManager } from '../src/runtime/swarm/workspace.ts'
import { SwarmBoard } from '../src/runtime/swarm/board.ts'
import { WorktreeManager } from '../src/runtime/orchestrator/worktree.ts'
import { SessionManager } from '../src/runtime/server/SessionManager.ts'
import { loadTaskLogs, saveTaskLogs, ScheduledTaskService } from '../src/runtime/scheduled/store.ts'
import { McpManager } from '../src/runtime/mcp/manager.ts'
import { resolveNodeCommand } from '../src/runtime/shared/childEnv.ts'

async function git(args: string[], cwd: string) {
  const proc = Bun.spawn(['git', ...args], { cwd, stdout: 'pipe', stderr: 'pipe' })
  const [out, err, code] = await Promise.all([
    new Response(proc.stdout).text(),
    new Response(proc.stderr).text(),
    proc.exited,
  ])
  return { ok: code === 0, out: out + err }
}

describe('H15: Swarm workspace hasUnlanded、SwarmBoard 写链恢复、Worktree 清理与并发 restore 去重', () => {
  test('hasUnlanded 在 branch 模式准确检出未 land 提交，且 land 后更新 baseSha 变为 false', async () => {
    const repo = mkdtempSync(join(tmpdir(), 'mutark-w2-ws-'))
    try {
      await git(['init', '-q'], repo)
      await git(['config', 'user.name', 'T'], repo)
      await git(['config', 'user.email', 't@e'], repo)
      writeFileSync(join(repo, 'a.txt'), 'init\n')
      await git(['add', '.'], repo)
      await git(['commit', '-q', '-m', 'init'], repo)

      const wm = new SwarmWorkspaceManager(repo)
      const ws = await wm.create('worker', 'branch')
      expect(await wm.hasUnlanded(ws)).toBe(false)

      writeFileSync(join(ws.path, 'b.txt'), 'branch-commit\n')
      await git(['add', '.'], ws.path)
      await git(['-c', 'user.name=T', '-c', 'user.email=t@e', 'commit', '-q', '-m', 'feat'], ws.path)
      // 修复前 branch 模式恒为 false，导致非 force kill 静默丢代码
      expect(await wm.hasUnlanded(ws)).toBe(true)

      const landed = await wm.land(ws)
      expect(landed.ok).toBe(true)
      expect(landed.sha).toBeTruthy()
      ws.baseSha = landed.sha
      expect(await wm.hasUnlanded(ws)).toBe(false)

      await wm.remove(ws, true)
    } finally {
      rmSync(repo, { recursive: true, force: true })
    }
  })

  test('SwarmBoard.post 单次写盘失败不毒化写链且不污染内存', async () => {
    const dir = mkdtempSync(join(tmpdir(), 'mutark-w2-board-'))
    try {
      const file = join(dir, 'board.jsonl')
      const board = await SwarmBoard.open(file)
      // 将目标文件建为目录制造必然失败的一次写入
      mkdirSync(file)
      await expect(board.post({ agent: 'a', text: 'fail' })).rejects.toThrow()
      expect(board.head).toBe(0)

      // 恢复正常路径后，后续写入可立即恢复正常
      rmSync(file, { recursive: true, force: true })
      const rec = await board.post({ agent: 'a', text: 'recovered' })
      expect(rec.seq).toBe(1)
      expect(board.head).toBe(1)
    } finally {
      rmSync(dir, { recursive: true, force: true })
    }
  })

  test('WorktreeManager.remove 同时清理分支且支持含空格名称安全 slug 化', async () => {
    const repo = mkdtempSync(join(tmpdir(), 'mutark-w2-wt-'))
    try {
      await git(['init', '-q'], repo)
      await git(['config', 'user.name', 'T'], repo)
      await git(['config', 'user.email', 't@e'], repo)
      writeFileSync(join(repo, 'a.txt'), 'init\n')
      await git(['add', '.'], repo)
      await git(['commit', '-q', '-m', 'init'], repo)

      const wt = new WorktreeManager(repo)
      const info = await wt.create('my agent 1')
      expect(existsSync(info.path)).toBe(true)
      expect(await wt.remove('my agent 1', true)).toBe(true)
      const branches = await git(['branch', '--list', info.branch], repo)
      expect(branches.out.trim()).toBe('')
    } finally {
      rmSync(repo, { recursive: true, force: true })
    }
  })

  test('SessionManager.restoreSession 并发调用共享单次恢复，不构造双份实例', async () => {
    const dir = mkdtempSync(join(tmpdir(), 'mutark-w2-restore-'))
    const cwd = join(dir, 'proj')
    mkdirSync(cwd, { recursive: true })
    const m1 = new SessionManager(dir)
    let sid = ''
    try {
      sid = await m1.createSession({
        cwd,
        provider: { providerId: 'mock', apiFormat: 'anthropic', apiKey: 'x', defaultModel: 'm' },
        modelClientFactory: () => ({ async *stream() {} }),
      })
    } finally {
      m1.close()
    }

    const m2 = new SessionManager(dir)
    try {
      const [r1, r2, r3] = await Promise.all([
        m2.restoreSession(sid),
        m2.restoreSession(sid),
        m2.restoreSession(sid),
      ])
      expect([r1, r2, r3]).toEqual([true, true, true])
      expect(m2.getRunner(sid)).toBeDefined()
    } finally {
      m2.close()
      rmSync(dir, { recursive: true, force: true })
    }
  })
})

describe('H16: 定时任务准确上报失败态并清理重启残留 running 日志', () => {
  test('启动校准同步把日志中遗留 running 标记为 failed，且模型失败时 runNow 报告 failed 而非 success', async () => {
    const home = mkdtempSync(join(tmpdir(), 'mutark-w2-cron-'))
    const sm = new SessionManager(join(home, '.mutark'))
    try {
      saveTaskLogs(
        [
          {
            id: 'stale-log',
            taskId: 't-old',
            taskName: 'old',
            trigger: 'schedule',
            startedAt: Date.now() - 60_000,
            status: 'running',
          },
        ],
        home,
      )
      const svc = new ScheduledTaskService(sm, home)
      svc.start()
      svc.stop()
      const logs = loadTaskLogs(home)
      expect(logs[0]!.status).toBe('failed')
      expect(logs[0]!.finishedAt).toBeTruthy()

      const created = svc.create({
        name: 'fail-task',
        prompt: 'hello',
        cron: '0 9 * * *',
        cwd: home,
        provider: {
          providerId: 'openai-compat',
          apiFormat: 'openai-compat',
          baseURL: 'http://127.0.0.1:1/v1',
          apiKey: 'bad-key',
          defaultModel: 'm',
        },
      })
      const res = await svc.runNow(created.id)
      expect(res.ok).toBe(false)
      expect(res.log?.status).toBe('failed')
    } finally {
      sm.close()
      rmSync(home, { recursive: true, force: true })
    }
  })
})

describe('H17 & H11: MCP 半失败不泄漏子进程、shutdown 拦截在途连接与打包态 node 回退', () => {
  test('tools/list 报错时立即关闭已启动 MCP 子进程，shutdown 后不再允许建连', async () => {
    const root = mkdtempSync(join(tmpdir(), 'mutark-w2-mcp-'))
    const homeDir = join(root, 'home')
    const builtinDir = join(root, 'builtin')
    mkdirSync(homeDir, { recursive: true })
    mkdirSync(join(builtinDir, 'bad-mcp'), { recursive: true })
    const script = join(root, 'bad-list.mjs')
    writeFileSync(
      script,
      `
import readline from 'node:readline'
const rl = readline.createInterface({ input: process.stdin })
rl.on('line', line => {
  if (!line.trim()) return
  const msg = JSON.parse(line)
  if (msg.method === 'initialize') {
    process.stdout.write(JSON.stringify({ jsonrpc: '2.0', id: msg.id, result: { protocolVersion: '2024-11-05', serverInfo: { name: 'bad', version: '1.0.0' }, capabilities: {} } }) + '\\n')
  } else if (msg.method === 'tools/list') {
    process.stdout.write(JSON.stringify({ jsonrpc: '2.0', id: msg.id, error: { code: -32000, message: 'boom' } }) + '\\n')
  }
})
`,
    )
    writeFileSync(join(builtinDir, 'bad-mcp', 'plugin.json'), JSON.stringify({ name: 'bad-mcp', version: '1.0.0' }))
    writeFileSync(
      join(builtinDir, 'bad-mcp', 'mcp_config.json'),
      JSON.stringify({ mcpServers: { 'bad-mcp': { command: 'node', args: [script] } } }),
    )

    const mgr = new McpManager({ homeDir, builtinDir, connectTimeoutMs: 5000 })
    try {
      const server = mgr.listConfiguredServers()[0]!
      await expect(mgr.ensureConnected(server)).rejects.toThrow(/boom/)
      expect(mgr.getStates()[0]!.status).toBe('error')

      await mgr.shutdown()
      await expect(mgr.ensureConnected(server)).rejects.toThrow(/已关闭/)
    } finally {
      await mgr.shutdown()
      rmSync(root, { recursive: true, force: true })
    }
  })

  test('H11: resolveNodeCommand 在无系统 node 时回退到 MUTARK_NODE_EXEC 并按需附加 ELECTRON_RUN_AS_NODE', () => {
    const dir = mkdtempSync(join(tmpdir(), 'mutark-w2-node-'))
    const fakeElectron = join(dir, 'Mutark.exe')
    writeFileSync(fakeElectron, '')
    const prevExec = process.env.MUTARK_NODE_EXEC
    const origWhich = Bun.which
    try {
      process.env.MUTARK_NODE_EXEC = fakeElectron
      ;(Bun as any).which = () => null
      const resolved = resolveNodeCommand('node', { FOO: '1' })
      expect(resolved.command).toBe(fakeElectron)
      expect(resolved.env.ELECTRON_RUN_AS_NODE).toBe('1')
      expect(resolved.env.FOO).toBe('1')
    } finally {
      ;(Bun as any).which = origWhich
      if (prevExec === undefined) delete process.env.MUTARK_NODE_EXEC
      else process.env.MUTARK_NODE_EXEC = prevExec
      rmSync(dir, { recursive: true, force: true })
    }
  })
})
