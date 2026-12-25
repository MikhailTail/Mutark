/**
 * SQLite 索引 —— 会话/消息/任务/团队计划的快速查询层
 *
 * 使用 bun:sqlite。SQLite 只是"索引/投影"，jsonl 才是真相源：
 * SQLite 可随时从 jsonl 重建。写库只由 Runtime Server 进程负责
 * （Worker 通过 MessagePort 请求写），避免多进程竞态。
 *
 * 使用 WAL 模式提升并发读性能。
 */

import { Database } from 'bun:sqlite'
import { mkdirSync } from 'node:fs'
import { dirname } from 'node:path'

export interface SessionRow {
  id: string
  cwd: string
  title: string
  createdAt: number
  updatedAt: number
  lastSeq: number
  /** 以下为持久化扩展列（恢复会话用） */
  model?: string
  permissionMode?: string
  providerJson?: string
  messageCount?: number
}

export interface TaskRow {
  taskId: string
  sessionId: string
  subject: string
  description: string | null
  status: string
  ownerId: string | null
  blockedBy: string // JSON 数组字符串
  updatedAt: number
}

export interface AgentRow {
  agentId: string
  sessionId: string
  name: string
  role: string | null
  parentAgentId: string | null
  teamName: string | null
  worktree: string | null
  planId: string | null
  status: string
  color: string | null
  agentType: string
  updatedAt: number
}

export class IndexDb {
  private db: Database

  constructor(dbPath: string) {
    mkdirSync(dirname(dbPath), { recursive: true })
    this.db = new Database(dbPath, { create: true })
    this.db.exec('PRAGMA journal_mode = WAL;')
    this.db.exec('PRAGMA busy_timeout = 5000;')
    this.initSchema()
  }

  private initSchema(): void {
    this.db.exec(`
      CREATE TABLE IF NOT EXISTS sessions (
        id TEXT PRIMARY KEY,
        cwd TEXT NOT NULL,
        title TEXT NOT NULL DEFAULT '',
        createdAt INTEGER NOT NULL,
        updatedAt INTEGER NOT NULL,
        lastSeq INTEGER NOT NULL DEFAULT 0
      );

      CREATE TABLE IF NOT EXISTS tasks (
        taskId TEXT PRIMARY KEY,
        sessionId TEXT NOT NULL,
        subject TEXT NOT NULL,
        description TEXT,
        status TEXT NOT NULL,
        ownerId TEXT,
        blockedBy TEXT NOT NULL DEFAULT '[]',
        updatedAt INTEGER NOT NULL
      );
      CREATE INDEX IF NOT EXISTS idx_tasks_session ON tasks(sessionId);

      CREATE TABLE IF NOT EXISTS agents (
        agentId TEXT PRIMARY KEY,
        sessionId TEXT NOT NULL,
        name TEXT NOT NULL,
        role TEXT,
        parentAgentId TEXT,
        teamName TEXT,
        worktree TEXT,
        planId TEXT,
        status TEXT NOT NULL,
        color TEXT,
        agentType TEXT NOT NULL,
        updatedAt INTEGER NOT NULL
      );
      CREATE INDEX IF NOT EXISTS idx_agents_session ON agents(sessionId);

      CREATE TABLE IF NOT EXISTS team_plans (
        planId TEXT PRIMARY KEY,
        sessionId TEXT NOT NULL,
        teamName TEXT NOT NULL,
        revision INTEGER NOT NULL,
        state TEXT NOT NULL,
        record TEXT NOT NULL,
        updatedAt INTEGER NOT NULL
      );
      CREATE INDEX IF NOT EXISTS idx_plans_session ON team_plans(sessionId);
    `)

    // 兼容旧库：补 sessions 的新列（模型/权限/供应商配置/消息计数）
    const cols = this.db.query('PRAGMA table_info(sessions)').all() as Array<{ name: string }>
    const have = new Set(cols.map(c => c.name))
    const addCol = (name: string, def: string) => {
      if (!have.has(name)) this.db.exec(`ALTER TABLE sessions ADD COLUMN ${name} ${def}`)
    }
    addCol('model', "TEXT DEFAULT ''")
    addCol('permissionMode', "TEXT DEFAULT 'default'")
    addCol('providerJson', "TEXT DEFAULT ''")
    addCol('messageCount', 'INTEGER DEFAULT 0')
  }

  // ---- sessions ----
  upsertSession(row: SessionRow): void {
    this.db
      .query(
        `INSERT INTO sessions (id, cwd, title, createdAt, updatedAt, lastSeq, model, permissionMode, providerJson, messageCount)
         VALUES ($id, $cwd, $title, $createdAt, $updatedAt, $lastSeq, $model, $permissionMode, $providerJson, $messageCount)
         ON CONFLICT(id) DO UPDATE SET
           cwd=excluded.cwd,
           title=excluded.title,
           updatedAt=excluded.updatedAt,
           lastSeq=excluded.lastSeq,
           model=COALESCE(NULLIF(excluded.model, ''), sessions.model),
           permissionMode=COALESCE(NULLIF(excluded.permissionMode, ''), sessions.permissionMode),
           providerJson=COALESCE(NULLIF(excluded.providerJson, ''), sessions.providerJson),
           messageCount=CASE WHEN excluded.messageCount > 0 THEN excluded.messageCount ELSE sessions.messageCount END`,
      )
      .run({
        $id: row.id,
        $cwd: row.cwd,
        $title: row.title,
        $createdAt: row.createdAt,
        $updatedAt: row.updatedAt,
        $lastSeq: row.lastSeq,
        $model: row.model ?? '',
        $permissionMode: row.permissionMode ?? '',
        $providerJson: row.providerJson ?? '',
        $messageCount: row.messageCount ?? 0,
      })
  }

  /** 更新会话元信息（标题/模型/权限/供应商配置/消息计数），并刷新 updatedAt */
  updateSessionMeta(
    id: string,
    meta: { title?: string; model?: string; permissionMode?: string; providerJson?: string; messageCount?: number },
  ): void {
    const sets: string[] = []
    const params: Record<string, unknown> = { $id: id, $now: Date.now() }
    if (meta.title !== undefined) {
      sets.push('title=$title')
      params.$title = meta.title
    }
    if (meta.model !== undefined) {
      sets.push('model=$model')
      params.$model = meta.model
    }
    if (meta.permissionMode !== undefined) {
      sets.push('permissionMode=$pm')
      params.$pm = meta.permissionMode
    }
    if (meta.providerJson !== undefined) {
      sets.push('providerJson=$pj')
      params.$pj = meta.providerJson
    }
    if (meta.messageCount !== undefined) {
      sets.push('messageCount=$mc')
      params.$mc = meta.messageCount
    }
    sets.push('updatedAt=$now')
    this.db.query(`UPDATE sessions SET ${sets.join(', ')} WHERE id=$id`).run(params as Record<string, string | number>)
  }

  getSession(id: string): SessionRow | null {
    return (this.db.query('SELECT * FROM sessions WHERE id = $id').get({ $id: id }) as SessionRow) ?? null
  }

  updateSessionSeq(id: string, lastSeq: number): void {
    this.db
      .query('UPDATE sessions SET lastSeq = $seq, updatedAt = $now WHERE id = $id')
      .run({ $seq: lastSeq, $now: Date.now(), $id: id })
  }

  /** 删除会话记录及其关联的 tasks / agents / team_plans 子表记录（原子事务） */
  deleteSession(id: string): void {
    const tx = this.db.transaction((sid: string) => {
      this.db.query('DELETE FROM tasks WHERE sessionId = $id').run({ $id: sid })
      this.db.query('DELETE FROM agents WHERE sessionId = $id').run({ $id: sid })
      this.db.query('DELETE FROM team_plans WHERE sessionId = $id').run({ $id: sid })
      this.db.query('DELETE FROM sessions WHERE id = $id').run({ $id: sid })
    })
    tx(id)
  }

  listSessions(): SessionRow[] {
    return this.db.query('SELECT * FROM sessions ORDER BY updatedAt DESC').all() as SessionRow[]
  }

  // ---- tasks ----
  upsertTask(row: TaskRow): void {
    this.db
      .query(
        `INSERT INTO tasks (taskId, sessionId, subject, description, status, ownerId, blockedBy, updatedAt)
         VALUES ($taskId, $sessionId, $subject, $description, $status, $ownerId, $blockedBy, $updatedAt)
         ON CONFLICT(taskId) DO UPDATE SET
           subject=excluded.subject, description=excluded.description, status=excluded.status,
           ownerId=excluded.ownerId, blockedBy=excluded.blockedBy, updatedAt=excluded.updatedAt`,
      )
      .run({
        $taskId: row.taskId,
        $sessionId: row.sessionId,
        $subject: row.subject,
        $description: row.description,
        $status: row.status,
        $ownerId: row.ownerId,
        $blockedBy: row.blockedBy,
        $updatedAt: row.updatedAt,
      })
  }

  listTasks(sessionId: string): TaskRow[] {
    return this.db
      .query('SELECT * FROM tasks WHERE sessionId = $sid ORDER BY updatedAt ASC')
      .all({ $sid: sessionId }) as TaskRow[]
  }

  // ---- agents ----
  upsertAgent(row: AgentRow): void {
    this.db
      .query(
        `INSERT INTO agents (agentId, sessionId, name, role, parentAgentId, teamName, worktree, planId, status, color, agentType, updatedAt)
         VALUES ($agentId, $sessionId, $name, $role, $parentAgentId, $teamName, $worktree, $planId, $status, $color, $agentType, $updatedAt)
         ON CONFLICT(agentId) DO UPDATE SET
           name=excluded.name, role=excluded.role, parentAgentId=excluded.parentAgentId,
           teamName=excluded.teamName, worktree=excluded.worktree, planId=excluded.planId,
           status=excluded.status, color=excluded.color, agentType=excluded.agentType, updatedAt=excluded.updatedAt`,
      )
      .run({
        $agentId: row.agentId,
        $sessionId: row.sessionId,
        $name: row.name,
        $role: row.role,
        $parentAgentId: row.parentAgentId,
        $teamName: row.teamName,
        $worktree: row.worktree,
        $planId: row.planId,
        $status: row.status,
        $color: row.color,
        $agentType: row.agentType,
        $updatedAt: row.updatedAt,
      })
  }

  listAgents(sessionId: string): AgentRow[] {
    return this.db
      .query('SELECT * FROM agents WHERE sessionId = $sid ORDER BY updatedAt ASC')
      .all({ $sid: sessionId }) as AgentRow[]
  }

  // ---- team plans ----
  upsertPlan(planId: string, sessionId: string, teamName: string, revision: number, state: string, record: string): void {
    this.db
      .query(
        `INSERT INTO team_plans (planId, sessionId, teamName, revision, state, record, updatedAt)
         VALUES ($planId, $sessionId, $teamName, $revision, $state, $record, $now)
         ON CONFLICT(planId) DO UPDATE SET
           revision=excluded.revision, state=excluded.state, record=excluded.record, updatedAt=excluded.updatedAt`,
      )
      .run({ $planId: planId, $sessionId: sessionId, $teamName: teamName, $revision: revision, $state: state, $record: record, $now: Date.now() })
  }

  getPlan(planId: string): { planId: string; record: string } | null {
    return (this.db.query('SELECT planId, record FROM team_plans WHERE planId = $id').get({ $id: planId }) as any) ?? null
  }

  listPlans(sessionId: string): Array<{ planId: string; teamName: string; revision: number; state: string; record: string }> {
    return this.db
      .query('SELECT planId, teamName, revision, state, record FROM team_plans WHERE sessionId = $sid ORDER BY updatedAt ASC')
      .all({ $sid: sessionId }) as any
  }

  close(): void {
    this.db.close()
  }
}
