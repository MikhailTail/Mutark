/**
 * MemoryTab —— 设置页「记忆」管理面板（参照 cc-haha）
 *
 * 管理全局 / 项目级持久化记忆（~/.mutark/memory.json），
 * 支持搜索、按作用域筛选、新增/编辑/删除与启停切换。
 */

import { useEffect, useState } from 'react'
import type { MemoryItem, MemoryScope } from '../../api/client'
import { useMemoryStore } from '../../stores/memoryStore'
import { appConfirm } from '../../lib/appDialog'

export function MemoryTab({ baseUrl, cwd }: { baseUrl: string; cwd: string }) {
  const { items, settings, loading, error, load, reload, setAutoSave, add, patch, remove } = useMemoryStore()
  const [query, setQuery] = useState('')
  const [scopeFilter, setScopeFilter] = useState<'all' | MemoryScope>('all')
  const [adding, setAdding] = useState(false)
  const [draftContent, setDraftContent] = useState('')
  const [draftScope, setDraftScope] = useState<MemoryScope>('global')
  const [draftTags, setDraftTags] = useState('')
  const [editingId, setEditingId] = useState<string | null>(null)
  const [editContent, setEditContent] = useState('')
  const [saving, setSaving] = useState(false)

  useEffect(() => {
    void load(baseUrl)
  }, [baseUrl, load])

  const q = query.trim().toLowerCase()
  const filtered = items.filter(m => {
    if (scopeFilter !== 'all' && m.scope !== scopeFilter) return false
    if (!q) return true
    return (
      m.content.toLowerCase().includes(q) ||
      m.tags.some(t => t.toLowerCase().includes(q)) ||
      (m.cwd ?? '').toLowerCase().includes(q)
    )
  })

  const submitAdd = async () => {
    const content = draftContent.trim()
    if (!content) return
    setSaving(true)
    try {
      await add(
        {
          content,
          scope: draftScope,
          ...(draftScope === 'project' && cwd ? { cwd } : {}),
          tags: draftTags
            .split(/[,，]/)
            .map(t => t.trim())
            .filter(Boolean),
        },
        baseUrl,
      )
      setDraftContent('')
      setDraftTags('')
      setAdding(false)
    } catch {
      /* 错误已写入 store */
    } finally {
      setSaving(false)
    }
  }

  const submitEdit = async (item: MemoryItem) => {
    const content = editContent.trim()
    if (!content) return
    setSaving(true)
    try {
      await patch(item.id, { content }, baseUrl)
      setEditingId(null)
    } catch {
      /* ignore */
    } finally {
      setSaving(false)
    }
  }

  return (
    <section className="settings-section cu-section">
      <div className="skill-header">
        <div>
          <h3>记忆</h3>
          <p className="provider-desc">
            跨对话保留的用户偏好、项目规范与关键上下文（全局或当前项目）。主 Agent 与子 Agent 均可通过 Memory 工具读写。
          </p>
        </div>
        <div style={{ display: 'flex', gap: 8 }}>
          <button
            className="settings-btn primary"
            onClick={() => setAdding(v => !v)}
            disabled={!baseUrl}
          >
            {adding ? '取消' : '+ 添加记忆'}
          </button>
          <button className="settings-btn" onClick={() => void reload(baseUrl)} disabled={loading || !baseUrl}>
            {loading ? '…' : '↻ 刷新'}
          </button>
        </div>
      </div>

      {error && <div className="settings-probe err">✗ {error}</div>}

      <div className="cu-card">
        <div className="cu-row">
          <div className="cu-row-main">
            <div className="cu-row-title">对话后自主保存记忆</div>
            <div className="cu-row-desc">
              开启后，每轮对话结束时模型会自主判断是否值得将偏好、约定或关键上下文保存为长期记忆（自动去重，无价值内容不保存）。
            </div>
          </div>
          <label className="skill-toggle">
            <input
              type="checkbox"
              checked={settings.autoSave}
              disabled={!baseUrl}
              onChange={e => void setAutoSave(e.target.checked, baseUrl).catch(() => {})}
            />
            <span className="skill-toggle-track">
              <span className="skill-toggle-thumb" />
            </span>
          </label>
        </div>
      </div>

      <div style={{ display: 'flex', gap: 8, alignItems: 'center', flexWrap: 'wrap' }}>
        <input
          type="text"
          value={query}
          onChange={e => setQuery(e.target.value)}
          placeholder="搜索记忆内容、标签或项目路径…"
          style={{ flex: '1 1 220px' }}
        />
        <div className="cu-res-pills" style={{ paddingTop: 0 }}>
          {([
            ['all', '全部'],
            ['global', '全局'],
            ['project', '项目'],
          ] as const).map(([key, label]) => (
            <button
              key={key}
              type="button"
              className={`cu-res-pill ${scopeFilter === key ? 'active' : ''}`}
              onClick={() => setScopeFilter(key)}
            >
              {label}
            </button>
          ))}
        </div>
      </div>

      {adding && (
        <div className="cu-card cu-card-pad">
          <div className="cu-row-title">新增记忆</div>
          <div className="cu-res-pills" style={{ paddingTop: 0 }}>
            <button
              type="button"
              className={`cu-res-pill ${draftScope === 'global' ? 'active' : ''}`}
              onClick={() => setDraftScope('global')}
            >
              全局（跨项目生效）
            </button>
            <button
              type="button"
              className={`cu-res-pill ${draftScope === 'project' ? 'active' : ''}`}
              onClick={() => setDraftScope('project')}
            >
              当前项目（{cwd || '未设置'}）
            </button>
          </div>
          <textarea
            rows={3}
            value={draftContent}
            onChange={e => setDraftContent(e.target.value)}
            placeholder="例如：代码提交信息使用中文；项目使用 Bun 运行测试"
          />
          <input
            type="text"
            value={draftTags}
            onChange={e => setDraftTags(e.target.value)}
            placeholder="标签（可选，逗号分隔，如：偏好, 构建）"
          />
          <div style={{ display: 'flex', justifyContent: 'flex-end', gap: 8 }}>
            <button type="button" className="settings-btn" onClick={() => setAdding(false)}>
              取消
            </button>
            <button
              type="button"
              className="settings-btn primary"
              disabled={saving || !draftContent.trim()}
              onClick={() => void submitAdd()}
            >
              {saving ? '保存中…' : '保存'}
            </button>
          </div>
        </div>
      )}

      {!loading && filtered.length === 0 && (
        <div className="settings-empty">
          {items.length === 0
            ? '尚未保存任何记忆。你可以在这里手动添加，或在对话中让 Mutark 记住重要信息。'
            : '没有匹配的记忆。'}
        </div>
      )}

      {filtered.length > 0 && (
        <div className="cu-card">
          {filtered.map(m => {
            const isEditing = editingId === m.id
            return (
              <div key={m.id} className={`cu-row ${m.enabled ? '' : 'disabled'}`} style={{ flexDirection: 'column', alignItems: 'stretch', gap: 8 }}>
                {isEditing ? (
                  <>
                    <textarea
                      rows={3}
                      value={editContent}
                      onChange={e => setEditContent(e.target.value)}
                    />
                    <div style={{ display: 'flex', justifyContent: 'flex-end', gap: 6 }}>
                      <button type="button" className="skill-act" onClick={() => setEditingId(null)}>
                        取消
                      </button>
                      <button type="button" className="skill-act" disabled={saving} onClick={() => void submitEdit(m)}>
                        保存
                      </button>
                    </div>
                  </>
                ) : (
                  <div style={{ display: 'flex', alignItems: 'flex-start', gap: 12 }}>
                    <div className="cu-row-main" style={{ flex: 1 }}>
                      <div style={{ display: 'flex', alignItems: 'center', gap: 6, flexWrap: 'wrap' }}>
                        <span className="skill-source-tag">{m.scope === 'project' ? '项目' : '全局'}</span>
                        {m.tags.map(t => (
                          <span key={t} className="skill-source-tag">{t}</span>
                        ))}
                      </div>
                      <div className="cu-row-title" style={{ whiteSpace: 'pre-wrap', fontWeight: 400 }}>
                        {m.content}
                      </div>
                      {m.scope === 'project' && m.cwd && (
                        <div className="cu-row-desc" style={{ fontFamily: 'var(--font-mono)' }}>{m.cwd}</div>
                      )}
                    </div>
                    <div style={{ display: 'flex', alignItems: 'center', gap: 6, flex: 'none' }}>
                      <button
                        type="button"
                        className="skill-act"
                        onClick={() => {
                          setEditingId(m.id)
                          setEditContent(m.content)
                        }}
                      >
                        编辑
                      </button>
                      <button
                        type="button"
                        className="skill-act"
                        onClick={() => {
                          void appConfirm('确定删除这条记忆吗？', { title: '删除记忆', confirmText: '删除', danger: true }).then(ok => {
                            if (ok) void remove(m.id, baseUrl).catch(() => {})
                          })
                        }}
                      >
                        删除
                      </button>
                      <label className="skill-toggle" title={m.enabled ? '禁用' : '启用'}>
                        <input
                          type="checkbox"
                          checked={m.enabled}
                          onChange={e => void patch(m.id, { enabled: e.target.checked }, baseUrl).catch(() => {})}
                        />
                        <span className="skill-toggle-track">
                          <span className="skill-toggle-thumb" />
                        </span>
                      </label>
                    </div>
                  </div>
                )}
              </div>
            )
          })}
        </div>
      )}
    </section>
  )
}
