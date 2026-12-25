/**
 * Worktree 隔离 —— 为每个写类 sub-agent 分配独立 git worktree
 *
 * 原则：每个会写文件的 agent 独占一个 worktree，避免并发改同一目录互相覆盖。
 * 用 `git worktree add` 创建；任务无人使用时用 `git worktree remove` 清理。
 *
 * 不处理分支合并（由 leader 的 git 工具串行完成），只负责隔离环境。
 */

import { mkdir, rm } from 'node:fs/promises'
import { join } from 'node:path'
import { sanitizedChildEnv } from '../shared/childEnv.js'

export interface WorktreeInfo {
  agentId: string
  path: string
  branch: string
}

function sanitizeWorktreeSlug(raw: string): string {
  return raw.replace(/[^a-zA-Z0-9_-]+/g, '-').replace(/^-+|-+$/g, '').slice(0, 80) || 'agent'
}

export class WorktreeManager {
  private baseRepo: string
  private wtRoot: string
  private created = new Map<string, WorktreeInfo>()

  /**
   * @param baseRepo 主仓库根目录（git 仓库）
   * @param wtRoot  worktree 根目录，默认 <baseRepo>/.wt
   */
  constructor(baseRepo: string, wtRoot?: string) {
    this.baseRepo = baseRepo
    this.wtRoot = wtRoot ?? join(baseRepo, '.wt')
  }

  /** 创建 worktree，返回其路径与分支名 */
  async create(agentId: string, baseBranch = 'HEAD'): Promise<WorktreeInfo> {
    await mkdir(this.wtRoot, { recursive: true })
    const slug = sanitizeWorktreeSlug(agentId)
    const branch = `mutark/${slug}`
    const path = join(this.wtRoot, slug)

    const proc = Bun.spawn(['git', 'worktree', 'add', '-b', branch, path, baseBranch], {
      cwd: this.baseRepo,
      env: sanitizedChildEnv(),
      stdout: 'pipe',
      stderr: 'pipe',
    })
    // 并发排空 stdout 与 stderr，防止管道缓冲区满导致 proc.exited 死锁
    const [, err, code] = await Promise.all([
      new Response(proc.stdout).text(),
      new Response(proc.stderr).text(),
      proc.exited,
    ])
    if (code !== 0) {
      throw new Error(`git worktree add 失败: ${err.trim()}`)
    }

    const info: WorktreeInfo = { agentId, path, branch }
    this.created.set(agentId, info)
    return info
  }

  /** 移除某 agent 的 worktree 并清理其分支（有改动时 force=false 会失败） */
  async remove(agentId: string, force = false): Promise<boolean> {
    const info = this.created.get(agentId)
    if (!info) return false
    const args = ['worktree', 'remove', info.path]
    if (force) args.push('--force')
    const proc = Bun.spawn(['git', ...args], {
      cwd: this.baseRepo,
      env: sanitizedChildEnv(),
      stdout: 'pipe',
      stderr: 'pipe',
    })
    const [, , code] = await Promise.all([
      new Response(proc.stdout).text(),
      new Response(proc.stderr).text(),
      proc.exited,
    ])
    let removed = code === 0
    if (!removed && force) {
      await rm(info.path, { recursive: true, force: true }).catch(() => {})
      const prune = Bun.spawn(['git', 'worktree', 'prune'], {
        cwd: this.baseRepo,
        env: sanitizedChildEnv(),
        stdout: 'pipe',
        stderr: 'pipe',
      })
      await Promise.all([new Response(prune.stdout).text(), new Response(prune.stderr).text(), prune.exited])
      removed = true
    }
    if (removed) {
      const delBranch = Bun.spawn(['git', 'branch', '-D', info.branch], {
        cwd: this.baseRepo,
        env: sanitizedChildEnv(),
        stdout: 'pipe',
        stderr: 'pipe',
      })
      await Promise.all([new Response(delBranch.stdout).text(), new Response(delBranch.stderr).text(), delBranch.exited])
      this.created.delete(agentId)
      return true
    }
    return false
  }

  get(agentId: string): WorktreeInfo | undefined {
    return this.created.get(agentId)
  }

  list(): WorktreeInfo[] {
    return [...this.created.values()]
  }
}
