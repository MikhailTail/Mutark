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

import { join } from 'node:path'
import { rm } from 'node:fs/promises'
import { existsSync } from 'node:fs'

export interface WorkspaceResult {
  mode: 'share' | 'branch'
  path: string
  branch: string
}

interface RunResult {
  ok: boolean
  code: number
  stdout: string
  stderr: string
}

async function run(cmd: string[], cwd: string): Promise<RunResult> {
  try {
    const proc = Bun.spawn(cmd, { cwd, stdout: 'pipe', stderr: 'pipe' })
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
    if (mode === 'share') {
      const path = join(this.shareRoot, name)
      const branch = `mutark/share-${name}`
      const res = await run(['git', 'worktree', 'add', '-b', branch, path, 'HEAD'], this.baseRepo)
      if (!res.ok) throw new Error(`创建 share 工作区失败: ${res.stderr || res.stdout}`)
      return { mode, path, branch }
    }
    const path = join(this.branchRoot, name)
    const branch = `mutark/branch-${name}`
    const clone = await run(['git', 'clone', '--no-hardlinks', this.baseRepo, path], this.baseRepo)
    if (!clone.ok) throw new Error(`克隆 branch 工作区失败: ${clone.stderr || clone.stdout}`)
    const checkout = await run(['git', 'checkout', '-b', branch], path)
    if (!checkout.ok) throw new Error(`创建分支失败: ${checkout.stderr || checkout.stdout}`)
    return { mode, path, branch }
  }

  async isDirty(ws: { mode: string; path?: string }): Promise<boolean> {
    if (!ws.path || !existsSync(ws.path)) return false
    const res = await run(['git', 'status', '--porcelain'], ws.path)
    return res.ok && res.stdout.length > 0
  }

  /** 是否存在尚未 land 的提交（HEAD..branch） */
  async hasUnlanded(ws: { mode: string; path?: string; branch?: string }): Promise<boolean> {
    if (!ws.path || !ws.branch || !existsSync(ws.path)) return false
    const cwd = ws.mode === 'share' ? this.baseRepo : ws.path
    const res = await run(['git', 'rev-list', '--count', `HEAD..${ws.branch}`], cwd)
    return res.ok && Number(res.stdout) > 0
  }

  async remove(ws: { mode: string; path?: string }, force = false): Promise<{ ok: boolean; reason?: string }> {
    if (!ws.path || !existsSync(ws.path)) return { ok: true }
    if (ws.mode === 'share') {
      const args = ['git', 'worktree', 'remove', ws.path]
      if (force) args.push('--force')
      const res = await run(args, this.baseRepo)
      if (res.ok) return { ok: true }
      if (!force) return { ok: false, reason: res.stderr || '工作区有改动，需要 force' }
      await rm(ws.path, { recursive: true, force: true }).catch(() => {})
      return { ok: true }
    }
    if (!force) {
      const dirty = await this.isDirty(ws)
      if (dirty) return { ok: false, reason: '工作区有未提交改动，需要 force' }
    }
    await rm(ws.path, { recursive: true, force: true })
    return { ok: true }
  }

  /** 把成员 workspace 的提交 land 回主工作区（cherry-pick） */
  async land(ws: WorkspaceResult): Promise<{ ok: boolean; sha?: string; reason?: string }> {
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
    // 确认分支上有提交（至少比主仓库 HEAD 多）
    const count = await run(
      ws.mode === 'share'
        ? ['git', 'rev-list', '--count', `HEAD..${ws.branch}`]
        : ['git', 'rev-list', '--count', `HEAD..${ws.branch}`],
      ws.mode === 'share' ? this.baseRepo : ws.path,
    )
    if (count.ok && Number(count.stdout) === 0) {
      return { ok: false, reason: '该工作区没有待 land 的提交' }
    }

    let sha = head.stdout
    if (ws.mode === 'branch') {
      // 独立 clone：先把分支 fetch 进主仓库
      const fetched = await run(['git', 'fetch', ws.path, ws.branch], this.baseRepo)
      if (!fetched.ok) return { ok: false, reason: `fetch 失败: ${fetched.stderr}` }
      sha = (await run(['git', 'rev-parse', 'FETCH_HEAD'], this.baseRepo)).stdout
    }
    const pick = await run(['git', 'cherry-pick', sha], this.baseRepo)
    if (!pick.ok) {
      return {
        ok: false,
        reason: `cherry-pick 失败（可能存在冲突，请手动解决）: ${pick.stderr || pick.stdout}`,
      }
    }
    return { ok: true, sha }
  }
}
