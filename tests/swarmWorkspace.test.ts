import { describe, test, expect, beforeAll, afterAll } from 'bun:test'
import { mkdtempSync, rmSync, writeFileSync, existsSync, readFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { SwarmWorkspaceManager } from '../src/runtime/swarm/workspace.ts'

let root: string

async function git(args: string[], cwd: string): Promise<{ ok: boolean; out: string }> {
  const proc = Bun.spawn(['git', ...args], { cwd, stdout: 'pipe', stderr: 'pipe' })
  const out = await new Response(proc.stdout).text()
  const err = await new Response(proc.stderr).text()
  const code = await proc.exited
  return { ok: code === 0, out: out + err }
}

beforeAll(async () => {
  root = mkdtempSync(join(tmpdir(), 'mutark-ws-'))
  await git(['init', '-q'], root)
  await git(['config', 'user.name', 'T'], root)
  await git(['config', 'user.email', 't@e'], root)
  writeFileSync(join(root, 'a.txt'), 'hello\n')
  await git(['add', '.'], root)
  await git(['commit', '-q', '-m', 'init'], root)
})

afterAll(() => {
  rmSync(root, { recursive: true, force: true })
})

describe('SwarmWorkspaceManager（share/branch/land）', () => {
  test('share：worktree 创建、提交、land 回主工作区', async () => {
    const wm = new SwarmWorkspaceManager(root)
    const ws = await wm.create('parser', 'share')
    expect(existsSync(ws.path)).toBe(true)
    expect(ws.branch).toContain('mutark/share-parser')

    writeFileSync(join(ws.path, 'b.txt'), 'from workspace\n')
    await git(['add', '.'], ws.path)
    await git(['-c', 'user.name=T', '-c', 'user.email=t@e', 'commit', '-q', '-m', 'feat'], ws.path)

    const res = await wm.land(ws)
    expect(res.ok).toBe(true)
    expect(res.sha).toBeTruthy()
    expect(readFileSync(join(root, 'b.txt'), 'utf-8')).toContain('from workspace')
    // 清理工作区
    expect((await wm.remove(ws, true)).ok).toBe(true)
  })

  test('branch：独立 clone 创建，未提交改动时 remove 需要 force', async () => {
    const wm = new SwarmWorkspaceManager(root)
    const ws = await wm.create('ui', 'branch')
    expect(existsSync(ws.path)).toBe(true)
    writeFileSync(join(ws.path, 'dirty.txt'), 'dirty\n')
    expect(await wm.isDirty(ws)).toBe(true)
    const refused = await wm.remove(ws, false)
    expect(refused.ok).toBe(false)
    expect((await wm.remove(ws, true)).ok).toBe(true)
  })

  test('非 git 目录创建 share/branch 会明确报错', async () => {
    const plain = mkdtempSync(join(tmpdir(), 'mutark-nogit-'))
    try {
      const wm = new SwarmWorkspaceManager(plain)
      await expect(wm.create('x', 'share')).rejects.toThrow('不是 git 仓库')
    } finally {
      rmSync(plain, { recursive: true, force: true })
    }
  })
})
