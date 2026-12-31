/**
 * McpTab —— 设置页「MCP」管理面板（参照 cc-haha）
 *
 * 支持 stdio（本地命令）与 http（远程端点）两类 MCP 服务器：
 *   - 列表展示、启停开关、测试连接（真实 initialize + tools/list 握手）
 *   - 新增 / 编辑 / 删除服务器
 *   - 配置持久化于 ~/.mutark/mcp.json
 */

import { useEffect, useState } from 'react'
import type { McpServerConfig, McpTransport } from '../../api/client'
import { useMcpStore } from '../../stores/mcpStore'
import { appConfirm } from '../../lib/appDialog'

interface DraftServer {
  id: string
  name: string
  transport: McpTransport
  command: string
  argsText: string
  envText: string
  url: string
  headersText: string
  description: string
}

const EMPTY_DRAFT: DraftServer = {
  id: '',
  name: '',
  transport: 'stdio',
  command: '',
  argsText: '',
  envText: '',
  url: '',
  headersText: '',
  description: '',
}

function toDraft(s: McpServerConfig): DraftServer {
  return {
    id: s.id,
    name: s.name,
    transport: s.transport,
    command: s.command ?? '',
    argsText: (s.args ?? []).join(' '),
    envText: s.env ? JSON.stringify(s.env, null, 2) : '',
    url: s.url ?? '',
    headersText: s.headers ? JSON.stringify(s.headers, null, 2) : '',
    description: s.description ?? '',
  }
}

export function McpTab({ baseUrl }: { baseUrl: string }) {
  const { servers, loading, error, probeResults, testingId, load, reload, upsert, toggle, remove, test } = useMcpStore()
  const [editing, setEditing] = useState<DraftServer | null>(null)
  const [formError, setFormError] = useState<string | null>(null)
  const [saving, setSaving] = useState(false)

  useEffect(() => {
    void load(baseUrl)
  }, [baseUrl, load])

  const submitDraft = async () => {
    if (!editing) return
    setFormError(null)
    const name = editing.name.trim()
    if (!name) {
      setFormError('请填写服务器名称')
      return
    }
    let env: Record<string, string> | undefined
    let headers: Record<string, string> | undefined
    if (editing.transport === 'stdio') {
      if (!editing.command.trim()) {
        setFormError('stdio 类型请填写 command（例如 npx / node / python）')
        return
      }
      if (editing.envText.trim()) {
        try {
          env = JSON.parse(editing.envText) as Record<string, string>
        } catch {
          setFormError('环境变量 env 必须是合法 JSON 对象')
          return
        }
      }
    } else {
      if (!editing.url.trim()) {
        setFormError('http 类型请填写端点 URL')
        return
      }
      if (editing.headersText.trim()) {
        try {
          headers = JSON.parse(editing.headersText) as Record<string, string>
        } catch {
          setFormError('请求头 headers 必须是合法 JSON 对象')
          return
        }
      }
    }
    setSaving(true)
    try {
      const payload: Partial<McpServerConfig> = {
        ...(editing.id ? { id: editing.id } : {}),
        name,
        transport: editing.transport,
        enabled: editing.id ? (servers.find(s => s.id === editing.id)?.enabled ?? true) : true,
        ...(editing.description.trim() ? { description: editing.description.trim() } : {}),
        ...(editing.transport === 'stdio'
          ? {
              command: editing.command.trim(),
              args: editing.argsText.trim() ? editing.argsText.trim().split(/\s+/) : [],
              ...(env ? { env } : {}),
            }
          : {
              url: editing.url.trim(),
              ...(headers ? { headers } : {}),
            }),
      }
      await upsert(payload, baseUrl)
      setEditing(null)
    } catch (e) {
      setFormError((e as Error).message)
    } finally {
      setSaving(false)
    }
  }

  return (
    <section className="settings-section cu-section">
      <div className="skill-header">
        <div>
          <h3>MCP 服务器</h3>
          <p className="provider-desc">
            管理外部 Model Context Protocol（MCP）工具服务，配置持久化于 ~/.mutark/mcp.json，支持 stdio 与 HTTP 传输。
          </p>
        </div>
        <div style={{ display: 'flex', gap: 8 }}>
          <button
            className="settings-btn primary"
            onClick={() => {
              setFormError(null)
              setEditing({ ...EMPTY_DRAFT })
            }}
            disabled={!baseUrl}
          >
            + 添加服务器
          </button>
          <button className="settings-btn" onClick={() => void reload(baseUrl)} disabled={loading || !baseUrl}>
            {loading ? '…' : '↻ 刷新'}
          </button>
        </div>
      </div>

      {error && <div className="settings-probe err">✗ {error}</div>}

      {editing && (
        <div className="cu-card cu-card-pad">
          <div className="cu-row-title">{editing.id ? `编辑 MCP 服务器：${editing.name}` : '新增 MCP 服务器'}</div>
          <div className="cu-field">
            <div className="cu-row-desc">名称</div>
            <input
              type="text"
              value={editing.name}
              onChange={e => setEditing({ ...editing, name: e.target.value })}
              placeholder="例如：filesystem、github、context7"
            />
          </div>
          <div className="cu-field">
            <div className="cu-row-desc">传输方式</div>
            <div className="cu-res-pills">
              {(['stdio', 'http'] as const).map(t => (
                <button
                  key={t}
                  type="button"
                  className={`cu-res-pill ${editing.transport === t ? 'active' : ''}`}
                  onClick={() => setEditing({ ...editing, transport: t })}
                >
                  {t.toUpperCase()}
                </button>
              ))}
            </div>
          </div>

          {editing.transport === 'stdio' ? (
            <>
              <div className="cu-field">
                <div className="cu-row-desc">命令（command）</div>
                <input
                  type="text"
                  value={editing.command}
                  onChange={e => setEditing({ ...editing, command: e.target.value })}
                  placeholder="例如：npx"
                />
              </div>
              <div className="cu-field">
                <div className="cu-row-desc">参数（args，空格分隔）</div>
                <input
                  type="text"
                  value={editing.argsText}
                  onChange={e => setEditing({ ...editing, argsText: e.target.value })}
                  placeholder="例如：-y @modelcontextprotocol/server-filesystem D:/work"
                />
              </div>
              <div className="cu-field">
                <div className="cu-row-desc">环境变量 JSON（可选）</div>
                <textarea
                  rows={2}
                  value={editing.envText}
                  onChange={e => setEditing({ ...editing, envText: e.target.value })}
                  placeholder='{"API_KEY": "..."}'
                />
              </div>
            </>
          ) : (
            <>
              <div className="cu-field">
                <div className="cu-row-desc">端点 URL</div>
                <input
                  type="text"
                  value={editing.url}
                  onChange={e => setEditing({ ...editing, url: e.target.value })}
                  placeholder="例如：http://127.0.0.1:3001/mcp"
                />
              </div>
              <div className="cu-field">
                <div className="cu-row-desc">自定义请求头 JSON（可选）</div>
                <textarea
                  rows={2}
                  value={editing.headersText}
                  onChange={e => setEditing({ ...editing, headersText: e.target.value })}
                  placeholder='{"Authorization": "Bearer ..."}'
                />
              </div>
            </>
          )}

          <div className="cu-field">
            <div className="cu-row-desc">说明（可选）</div>
            <input
              type="text"
              value={editing.description}
              onChange={e => setEditing({ ...editing, description: e.target.value })}
              placeholder="简短描述此 MCP 提供的能力"
            />
          </div>

          {formError && <div className="settings-probe err">✗ {formError}</div>}

          <div style={{ display: 'flex', justifyContent: 'flex-end', gap: 8 }}>
            <button type="button" className="settings-btn" onClick={() => setEditing(null)}>
              取消
            </button>
            <button type="button" className="settings-btn primary" disabled={saving} onClick={() => void submitDraft()}>
              {saving ? '保存中…' : '保存'}
            </button>
          </div>
        </div>
      )}

      {!loading && servers.length === 0 && !editing && (
        <div className="settings-empty">
          尚未配置 MCP 服务器。点击右上角「+ 添加服务器」即可接入 stdio 或 HTTP MCP 服务。
        </div>
      )}

      {servers.length > 0 && (
        <div className="cu-card">
          {servers.map(s => {
            const probe = probeResults[s.id]
            const isTesting = testingId === s.id
            const summary =
              s.transport === 'stdio'
                ? [s.command, ...(s.args ?? [])].filter(Boolean).join(' ')
                : s.url || ''
            const statusLabel =
              s.status === 'connected'
                ? `已连接 · ${s.toolCount ?? 0} 个工具`
                : s.status === 'connecting'
                  ? '连接中…'
                  : s.status === 'error'
                    ? '连接错误'
                    : '待机'
            const statusColor =
              s.status === 'connected'
                ? 'var(--success, #16a34a)'
                : s.status === 'error'
                  ? 'var(--danger, #dc2626)'
                  : undefined
            return (
              <div key={s.id} className="cu-row" style={{ flexDirection: 'column', alignItems: 'stretch', gap: 8 }}>
                <div style={{ display: 'flex', alignItems: 'center', gap: 12 }}>
                  <div className="cu-row-main" style={{ flex: 1 }}>
                    <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
                      <span className="cu-row-title">{s.name}</span>
                      <span className="skill-source-tag">{s.transport.toUpperCase()}</span>
                      {s.fromPlugin && (
                        <span className="skill-source-tag">插件: {s.pluginName || s.name}</span>
                      )}
                      {s.status && (
                        <span className="skill-source-tag" style={statusColor ? { color: statusColor } : undefined}>
                          {statusLabel}
                        </span>
                      )}
                    </div>
                    <div className="cu-row-desc" style={{ fontFamily: 'var(--font-mono)', wordBreak: 'break-all' }}>
                      {summary}
                    </div>
                    {s.description && <div className="cu-row-desc">{s.description}</div>}
                    {s.lastError && !probe && (
                      <div className="cu-row-desc" style={{ color: 'var(--danger, #dc2626)' }}>
                        ✗ {s.lastError}
                      </div>
                    )}
                  </div>
                  <div style={{ display: 'flex', alignItems: 'center', gap: 6, flex: 'none' }}>
                    <button
                      type="button"
                      className="skill-act"
                      disabled={isTesting}
                      onClick={() => void test(s.id, baseUrl)}
                    >
                      {isTesting ? '测试中…' : '测试连接'}
                    </button>
                    {s.fromPlugin ? (
                      <span className="cu-row-desc" style={{ fontSize: 11 }}>请在插件页启停</span>
                    ) : (
                      <>
                        <button
                          type="button"
                          className="skill-act"
                          onClick={() => {
                            setFormError(null)
                            setEditing(toDraft(s))
                          }}
                        >
                          编辑
                        </button>
                        <button
                          type="button"
                          className="skill-act"
                          onClick={() => {
                            void appConfirm(`确定删除 MCP 服务器「${s.name}」吗？`, { title: '删除 MCP 服务器', confirmText: '删除', danger: true }).then(ok => {
                              if (ok) void remove(s.id, baseUrl).catch(() => {})
                            })
                          }}
                        >
                          删除
                        </button>
                        <label className="skill-toggle" title={s.enabled ? '禁用' : '启用'}>
                          <input
                            type="checkbox"
                            checked={s.enabled}
                            onChange={e => void toggle(s.id, e.target.checked, baseUrl).catch(() => {})}
                          />
                          <span className="skill-toggle-track">
                            <span className="skill-toggle-thumb" />
                          </span>
                        </label>
                      </>
                    )}
                  </div>
                </div>
                {probe && (
                  <div className={`settings-probe ${probe.ok ? 'ok' : 'err'}`} style={{ marginTop: 0 }}>
                    {probe.ok
                      ? `✓ 连接成功${probe.serverName ? `（${probe.serverName}${probe.serverVersion ? ` v${probe.serverVersion}` : ''}）` : ''} · 发现 ${probe.tools.length} 个工具${probe.tools.length > 0 ? `：${probe.tools.map(t => t.name).slice(0, 8).join(', ')}${probe.tools.length > 8 ? '…' : ''}` : ''}`
                      : `✗ ${probe.error || '连接失败'}`}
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
