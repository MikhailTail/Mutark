/**
 * SwarmWorkspaceManager —— inherit / share / branch 三种工作区
 *
 *   inherit: 直接使用主 cwd（读者/verifier）
 *   share:   git worktree（与主仓库共享对象库与 refs），分支 mutark/share-<name>
 *   branch:  独立 clone（完全隔离），分支 mutark/branch-<name>
 *
 * 作者在自己的 workspace 里 git add/commit；协调者用 land 把分支 cherry-pick 回主工作区。
 * kill 时删除 workspace（有未提交改动需 force；有未 land 的 commit 也会丢，需先 land）。
 */

import { join, resolve } from 'node:path'
import { rm } from 'node:fs/promises'
import { existsSync } from 'node:fs'
import { randomUUID } from 'node:crypto'
import { sanitizedChildEnv } from '../shared/childEnv.js'

/** 按主仓库粒度串行化 land()，防止并发 cherry-pick 冲突或覆盖临时 ref */
const landMutexByRepo = new Map<string, Promise<unknown>>()

async function withRepoLandLock<T>(baseRepo: string, fn: () => Promise<T>): Promise<T> {
  const key = process.platform === 'win32' ? resolve(baseRepo).toLowerCase() : resolve(baseRepo)
  const prev = landMutexByRepo.get(key) ?? Promise.resolve()
  const next = prev.then(fn, fn)
  const tail = next.then(() => {}, () => {})
  landMutexByRepo.set(key, tail)
  try {
    return await next
  } finally {
    if (landMutexByRepo.get(key) === tail) landMutexByRepo.delete(key)
  }
}

async function rmWithRetry(target: string): Promise<void> {
  for (let i = 0; i < 4; i++) {
    try {
      await rm(target, { recursive: true, force: true })
      return
    } catch (err) {
      const code = (err as NodeJS.ErrnoException | null)?.code
      if (i < 3 && (code === 'EBUSY' || code === 'EPERM' || code === 'ENOTEMPTY')) {
        await new Promise(r => setTimeout(r, 150 * (i + 1)))
        continue
      }
      throw err
    }
  }
}

export interface WorkspaceResult {
  mode: 'share' | 'branch'
  path: string
  branch: string
  baseSha?: string
}

interface RunResult {
  ok: boolean
  code: number
  stdout: string
  stderr: string
}

async function run(cmd: string[], cwd: string): Promise<RunResult> {
  try {
    const proc = Bun.spawn(cmd, { cwd, env: sanitizedChildEnv(), stdout: 'pipe', stderr: 'pipe' })
    const [stdout, stderr] = await Promise.all([
      new Response(proc.stdout).text(),
      new Response(proc.stderr).text(),
    ])
    const code = await proc.exited
    return { ok: code === 0, code, stdout: stdout.trim(), stderr: stderr.trim() }
  } catch (err) {
    return { ok: false, code: -1, stdout: '', stderr: (err as Error).message }
  }
}

export class SwarmWorkspaceManager {
  private readonly shareRoot: string
  private readonly branchRoot: string

  constructor(private readonly baseRepo: string) {
    this.shareRoot = join(baseRepo, '.wt', 'swarm')
    this.branchRoot = join(baseRepo, '.wt', 'swarm-branches')
  }

  async isGitRepo(): Promise<boolean> {
    const res = await run(['git', 'rev-parse', '--is-inside-work-tree'], this.baseRepo)
    return res.ok && res.stdout === 'true'
  }

  async create(name: string, mode: 'share' | 'branch'): Promise<WorkspaceResult> {
    if (!(await this.isGitRepo())) {
      throw new Error('当前目录不是 git 仓库，无法使用 share/branch 工作区（可改用 inherit）')
    }
    const baseHead = await run(['git', 'rev-parse', 'HEAD'], this.baseRepo)
    if (!baseHead.ok || !baseHead.stdout) {
      throw new Error(`获取基准提交失败: ${baseHead.stderr || baseHead.stdout}`)
    }
    const baseSha = baseHead.stdout
    if (mode === 'share') {
      const path = join(this.shareRoot, name)
      const branch = `mutark/share-${name}`
      const res = await run(['git', 'worktree', 'add', '-b', branch, path, baseSha], this.baseRepo)
      if (!res.ok) throw new Error(`创建 share 工作区失败: ${res.stderr || res.stdout}`)
      return { mode, path, branch, baseSha }
    }
    const path = join(this.branchRoot, name)
    const branch = `mutark/branch-${name}`
    const clone = await run(['git', 'clone', '--shared', this.baseRepo, path], this.baseRepo)
    if (!clone.ok) throw new Error(`克隆 branch 工作区失败: ${clone.stderr || clone.stdout}`)
    const checkout = await run(['git', 'checkout', '-b', branch], path)
    if (!checkout.ok) throw new Error(`创建分支失败: ${checkout.stderr || checkout.stdout}`)
    return { mode, path, branch, baseSha }
  }

  async isDirty(ws: { mode: string; path?: string }): Promise<boolean> {
    if (!ws.path || !existsSync(ws.path)) return false
    const res = await run(['git', 'status', '--porcelain'], ws.path)
    return res.ok && res.stdout.length > 0
  }

  /** 是否存在尚未 land 的提交（以 baseSha 为基准，同时准确覆盖 share 与 branch 模式） */
  async hasUnlanded(ws: { mode: string; path?: string; branch?: string; baseSha?: string }): Promise<boolean> {
    if (!ws.path || !ws.branch || !existsSync(ws.path)) return false
    if (ws.baseSha) {
      const res = await run(['git', 'rev-list', '--count', `${ws.baseSha}..${ws.branch}`], ws.path)
      return res.ok && Number(res.stdout) > 0
    }
    if (ws.mode === 'share') {
      const res = await run(['git', 'rev-list', '--count', `HEAD..${ws.branch}`], this.baseRepo)
      return res.ok && Number(res.stdout) > 0
    }
    // branch 模式缺少 baseSha 时，与 origin/HEAD 对比兜底
    const res = await run(['git', 'rev-list', '--count', `origin/HEAD..${ws.branch}`], ws.path)
    return res.ok && Number(res.stdout) > 0
  }

  async remove(ws: { mode: string; path?: string; branch?: string }, force = false): Promise<{ ok: boolean; reason?: string }> {
    if (ws.mode === 'share') {
      if (ws.path && existsSync(ws.path)) {
        const args = ['git', 'worktree', 'remove', ws.path]
        if (force) args.push('--force')
        const res = await run(args, this.baseRepo)
        if (!res.ok) {
          if (!force) return { ok: false, reason: res.stderr || '工作区有改动，需要 force' }
          await rmWithRetry(ws.path).catch(() => {})
          await run(['git', 'worktree', 'prune'], this.baseRepo)
        }
      }
      if (ws.branch) {
        await run(['git', 'branch', '-D', ws.branch], this.baseRepo)
      }
      return { ok: true }
    }
    if (!ws.path || !existsSync(ws.path)) return { ok: true }
    if (!force) {
      const dirty = await this.isDirty(ws)
      if (dirty) return { ok: false, reason: '工作区有未提交改动，需要 force' }
    }
    await rmWithRetry(ws.path)
    return { ok: true }
  }

  /** 把成员 workspace 的提交（baseSha..branch）land 回主工作区（cherry-pick，按主仓加锁串行化） */
  async land(ws: WorkspaceResult): Promise<{ ok: boolean; sha?: string; conflicts?: string[]; reason?: string }> {
    return withRepoLandLock(this.baseRepo, async () => {
      if (!existsSync(ws.path)) return { ok: false, reason: '工作区目录不存在' }
      const dirty = await this.isDirty(ws)
      if (dirty) return { ok: false, reason: '工作区有未提交改动，请先在 workspace 内 commit' }

      // 只检查已跟踪文件的改动：workspace 目录本身位于 .wt/ 下，不应把主仓库判脏
      const baseDirty = await run(['git', 'status', '--porcelain', '--untracked-files=no'], this.baseRepo)
      if (baseDirty.ok && baseDirty.stdout.length > 0) {
        return { ok: false, reason: '主工作区有未提交改动，请先提交/暂存后再 land' }
      }

      const head = await run(['git', 'rev-parse', '--verify', ws.branch], ws.mode === 'share' ? this.baseRepo : ws.path)
      if (!head.ok) return { ok: false, reason: `分支 ${ws.branch} 还没有提交` }

      let targetRef = ws.branch
      let tempRef: string | null = null
      let sha = head.stdout
      try {
        if (ws.mode === 'branch') {
          // 独立 clone：拉取到独立临时 ref，避免覆盖全局 FETCH_HEAD
          tempRef = `refs/mutark/land-${randomUUID().slice(0, 8)}`
          const fetched = await run(['git', 'fetch', ws.path, `${ws.branch}:${tempRef}`], this.baseRepo)
          if (!fetched.ok) return { ok: false, reason: `fetch 失败: ${fetched.stderr}` }
          targetRef = tempRef
          sha = (await run(['git', 'rev-parse', tempRef], this.baseRepo)).stdout || head.stdout
        }

        const rangeBase = ws.baseSha ?? 'HEAD'
        const count = await run(['git', 'rev-list', '--count', `${rangeBase}..${targetRef}`], this.baseRepo)
        if (count.ok && Number(count.stdout) === 0) {
          return { ok: false, reason: '该工作区没有待 land 的提交' }
        }

        const pick = await run(['git', 'cherry-pick', `${rangeBase}..${targetRef}`], this.baseRepo)
        if (!pick.ok) {
          const diffU = await run(['git', 'diff', '--name-only', '--diff-filter=U'], this.baseRepo)
          const conflicts = diffU.ok && diffU.stdout ? diffU.stdout.split(/\r?\n/).filter(Boolean) : []
          await run(['git', 'cherry-pick', '--abort'], this.baseRepo)
          const detail = conflicts.length > 0 ? `冲突文件: ${conflicts.join(', ')}` : pick.stderr || pick.stdout
          return {
            ok: false,
            conflicts,
            reason: `cherry-pick 冲突（已自动 abort），${detail}`,
          }
        }
        return { ok: true, sha }
      } finally {
        if (tempRef) {
          await run(['git', 'update-ref', '-d', tempRef], this.baseRepo).catch(() => {})
        }
      }
    })
  }
}
