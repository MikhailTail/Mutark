/**
 * 设置 → 安全与权限（SecurityPermissionsTab）
 *
 * 集中管理对标 cc-haha 的细粒度本地安全策略：
 *   - 安全只读命令自动免审开关 & 高敏路径保护开关；
 *   - allow / ask / deny 三表细粒度权限规则（如 Bash(bun test:*)、Write(src/**)）；
 *   - 高敏路径例外清单与内置硬禁路径说明；
 *   - 子进程环境变量剥离扩展与透传白名单。
 */

import { useCallback, useEffect, useState, type FormEvent } from 'react'
import {
  addPermissionRuleApi,
  fetchPermissionRulesApi,
  removePermissionRuleApi,
  savePermissionRulesApi,
  type PermissionRulesConfig,
  type PermissionRulesSnapshot,
} from '../../api/client'

type RuleBucket = 'allow' | 'ask' | 'deny'

const BUCKET_META: Record<RuleBucket, { title: string; badge: string; placeholder: string; hint: string }> = {
  allow: {
    title: '允许规则（Allow）',
    badge: '自动放行',
    placeholder: '例如：Bash(bun test:*) 或 Write(src/**)',
    hint: '匹配规则的常规命令免弹窗；但高危/越界命令与 deny 规则仍优先拦截。',
  },
  ask: {
    title: '强制审批规则（Ask）',
    badge: '每次确认',
    placeholder: '例如：Bash(git push:*) 或 Write(package.json)',
    hint: '即便处于自动接受编辑或已设 allow 规则，命中仍强制人工确认。',
  },
  deny: {
    title: '拒绝规则（Deny）',
    badge: '始终拒绝',
    placeholder: '例如：Bash(rm:*) 或 Read(.env)',
    hint: '最高优先级（仅次于内置硬禁），压过 allow 与跳过权限模式。',
  },
}

export function SecurityPermissionsTab({ baseUrl }: { baseUrl: string }) {
  const [snap, setSnap] = useState<PermissionRulesSnapshot | null>(null)
  const [loading, setLoading] = useState(true)
  const [saving, setSaving] = useState(false)
  const [err, setErr] = useState<string | null>(null)
  const [toast, setToast] = useState<string | null>(null)

  const [activeBucket, setActiveBucket] = useState<RuleBucket>('allow')
  const [newRule, setNewRule] = useState('')
  const [newPathAllow, setNewPathAllow] = useState('')
  const [newEnvStrip, setNewEnvStrip] = useState('')
  const [newEnvPass, setNewEnvPass] = useState('')

  const showToast = (msg: string) => {
    setToast(msg)
    setTimeout(() => setToast(prev => (prev === msg ? null : prev)), 2500)
  }

  const reload = useCallback(async () => {
    if (!baseUrl) return
    setLoading(true)
    setErr(null)
    try {
      const data = await fetchPermissionRulesApi(baseUrl)
      setSnap(data)
    } catch (e) {
      setErr((e as Error).message)
    } finally {
      setLoading(false)
    }
  }, [baseUrl])

  useEffect(() => {
    void reload()
  }, [reload])

  const updateConfig = async (patch: Partial<PermissionRulesConfig>, okMsg = '已保存') => {
    setSaving(true)
    setErr(null)
    try {
      const next = await savePermissionRulesApi(baseUrl, patch)
      setSnap(next)
      showToast(okMsg)
    } catch (e) {
      setErr((e as Error).message)
    } finally {
      setSaving(false)
    }
  }

  const handleAddRule = async (e: FormEvent) => {
    e.preventDefault()
    const clean = newRule.trim()
    if (!clean) return
    setSaving(true)
    setErr(null)
    try {
      const next = await addPermissionRuleApi(baseUrl, activeBucket, clean)
      setSnap(next)
      setNewRule('')
      showToast(`已添加到 ${BUCKET_META[activeBucket].badge}`)
    } catch (e) {
      setErr((e as Error).message)
    } finally {
      setSaving(false)
    }
  }

  const handleRemoveRule = async (bucket: RuleBucket, rule: string) => {
    setSaving(true)
    setErr(null)
    try {
      const next = await removePermissionRuleApi(baseUrl, bucket, rule)
      setSnap(next)
      showToast('已删除规则')
    } catch (e) {
      setErr((e as Error).message)
    } finally {
      setSaving(false)
    }
  }

  const appendListField = async (
    field: 'sensitivePathAllowlist' | 'extraStrippedEnvKeys' | 'envPassthroughAllowlist',
    rawValue: string,
    clearInput: () => void,
  ) => {
    if (!snap) return
    const val = rawValue.trim()
    if (!val) return
    const next = [...snap.config[field], val]
    await updateConfig({ [field]: next }, '已更新')
    clearInput()
  }

  const removeListField = async (
    field: 'sensitivePathAllowlist' | 'extraStrippedEnvKeys' | 'envPassthroughAllowlist',
    target: string,
  ) => {
    if (!snap) return
    const next = snap.config[field].filter(x => x !== target)
    await updateConfig({ [field]: next }, '已移除')
  }

  const cfg = snap?.config

  return (
    <section className="settings-section sec-perm-section">
      <div className="mc-header">
        <div>
          <h3>安全与权限</h3>
          <p className="mc-desc">
            管理细粒度工具权限规则、只读安全命令免审、敏感路径硬保护与子进程环境变量隔离。配置保存于本地{' '}
            <code>{snap?.path ?? '~/.mutark/permission-rules.json'}</code>，仅桌面本机可修改，手机与公网端禁止更改。
          </p>
        </div>
        <div className="mc-btn-row">
          {toast && <span className="mc-toast">✓ {toast}</span>}
          <button type="button" className="settings-btn" onClick={() => void reload()} disabled={loading || saving}>
            {loading ? '加载中…' : '↻ 刷新'}
          </button>
        </div>
      </div>

      {err && (
        <div className="mc-alert err">
          <div>
            <strong>操作失败</strong>
            <p>{err}</p>
          </div>
        </div>
      )}

      {cfg && (
        <div className="mc-stack">
          {/* 1. 核心安全开关 */}
          <div className="mc-card">
            <div className="mc-card-title">执行防线总开关</div>
            <div className="mc-switches" style={{ paddingTop: 0, borderTop: 'none' }}>
              <label className="mc-switch-row">
                <div>
                  <div className="mc-switch-title">可证明只读的安全 Bash 命令自动免审</div>
                  <div className="mc-card-sub">
                    自动放行无重定向、无越界的只读查询（如 <code>git status/diff/log</code>、<code>ls</code>、
                    <code>Get-ChildItem</code>、<code>bun --version</code>），显著减少日常确认弹窗。
                  </div>
                </div>
                <input
                  type="checkbox"
                  checked={cfg.autoAllowSafeReadOnlyBash}
                  disabled={saving}
                  onChange={e => void updateConfig({ autoAllowSafeReadOnlyBash: e.target.checked })}
                />
              </label>

              <label className="mc-switch-row">
                <div>
                  <div className="mc-switch-title">高敏凭据与 Git 钩子路径保护</div>
                  <div className="mc-card-sub">
                    即使开启「跳过权限」，也拦截读写 <code>~/.ssh</code>、<code>~/.aws</code>、浏览器凭据目录及写入{' '}
                    <code>.git/hooks</code>。Mutark 主密钥（<code>secret.key</code>）与本规则文件始终绝对硬禁，不受此开关影响。
                  </div>
                </div>
                <input
                  type="checkbox"
                  checked={cfg.protectSensitivePaths}
                  disabled={saving}
                  onChange={e => void updateConfig({ protectSensitivePaths: e.target.checked })}
                />
              </label>
            </div>
          </div>

          {/* 2. 细粒度权限规则三表（Allow / Ask / Deny） */}
          <div className="mc-card">
            <div className="mc-row-between">
              <div>
                <div className="mc-card-title">细粒度权限规则（优先级：拒绝 &gt; 高危命令 &gt; 强制审批 &gt; 允许）</div>
                <div className="mc-card-sub">
                  支持 <code>Tool</code>、<code>Bash(前缀:*)</code> 与文件路径 glob（如 <code>Write(src/**)</code>）。
                </div>
              </div>
              <div className="mc-seg">
                {(['allow', 'ask', 'deny'] as RuleBucket[]).map(b => (
                  <button
                    key={b}
                    type="button"
                    className={activeBucket === b ? 'active' : ''}
                    onClick={() => setActiveBucket(b)}
                  >
                    {BUCKET_META[b].badge} ({cfg[b].length})
                  </button>
                ))}
              </div>
            </div>

            <p className="mc-note">{BUCKET_META[activeBucket].hint}</p>

            <form className="sec-inline-form" onSubmit={e => void handleAddRule(e)}>
              <input
                className="mc-mono-input"
                value={newRule}
                placeholder={BUCKET_META[activeBucket].placeholder}
                onChange={e => setNewRule(e.target.value)}
                spellCheck={false}
              />
              <button type="submit" className="settings-btn primary" disabled={saving || !newRule.trim()}>
                ＋ 添加
              </button>
            </form>

            {cfg[activeBucket].length === 0 ? (
              <div className="mc-empty-devices">
                当前「{BUCKET_META[activeBucket].title}」为空。在聊天审批条点击「永久记住规则」或在此手动添加后即会显示在这里。
              </div>
            ) : (
              <div className="sec-rule-list">
                {cfg[activeBucket].map(rule => (
                  <div key={rule} className={`sec-rule-chip ${activeBucket}`}>
                    <code>{rule}</code>
                    <button
                      type="button"
                      disabled={saving}
                      aria-label={`移除规则 ${rule}`}
                      onClick={() => void handleRemoveRule(activeBucket, rule)}
                    >
                      ×
                    </button>
                  </div>
                ))}
              </div>
            )}
          </div>

          {/* 3. 敏感路径清单与例外 */}
          <div className="mc-card">
            <div className="mc-card-title">敏感路径硬保护与例外</div>
            <details className="mc-details">
              <summary>查看内置绝对硬禁与默认高敏路径清单</summary>
              <div className="mc-details-body">
                <div>
                  <strong>绝对硬禁（任何模式与例外均不可访问）：</strong>
                  <ul className="sec-plain-list">
                    {snap.builtinProtected.hardDeny.map(item => (
                      <li key={item}><code>{item}</code></li>
                    ))}
                  </ul>
                </div>
                <div>
                  <strong>默认高敏保护（可通过下方例外按需放行）：</strong>
                  <ul className="sec-plain-list">
                    {snap.builtinProtected.protectedDefaults.map(item => (
                      <li key={item}><code>{item}</code></li>
                    ))}
                  </ul>
                </div>
              </div>
            </details>

            <form
              className="sec-inline-form"
              onSubmit={e => {
                e.preventDefault()
                void appendListField('sensitivePathAllowlist', newPathAllow, () => setNewPathAllow(''))
              }}
            >
              <input
                className="mc-mono-input"
                value={newPathAllow}
                placeholder="添加高敏路径例外，例如 ~/.npmrc 或 ~/.ssh/config"
                onChange={e => setNewPathAllow(e.target.value)}
                spellCheck={false}
              />
              <button type="submit" className="settings-btn" disabled={saving || !newPathAllow.trim()}>
                ＋ 添加例外
              </button>
            </form>

            {cfg.sensitivePathAllowlist.length > 0 && (
              <div className="sec-rule-list">
                {cfg.sensitivePathAllowlist.map(item => (
                  <div key={item} className="sec-rule-chip">
                    <code>{item}</code>
                    <button
                      type="button"
                      disabled={saving}
                      onClick={() => void removeListField('sensitivePathAllowlist', item)}
                    >
                      ×
                    </button>
                  </div>
                ))}
              </div>
            )}
          </div>

          {/* 4. 子进程环境变量清洗 */}
          <div className="mc-card">
            <div className="mc-card-title">子进程环境变量隔离</div>
            <p className="mc-note">
              启动 Bash / MCP / 脚本子进程时，永久剥离 <code>{snap.alwaysStrippedEnvKeys.join(', ')}</code>，默认剥离{' '}
              <code>{snap.defaultStrippedEnvKeys.join(', ')}</code>；保留常规开发工具变量（如 <code>GITHUB_TOKEN</code>、
              <code>AWS_*</code>）以免影响本地 CLI 工作流。
            </p>

            <div className="sec-env-grid">
              <div>
                <div className="mc-sublist-title" style={{ marginBottom: 6 }}>额外剥离变量</div>
                <form
                  className="sec-inline-form"
                  onSubmit={e => {
                    e.preventDefault()
                    void appendListField('extraStrippedEnvKeys', newEnvStrip, () => setNewEnvStrip(''))
                  }}
                >
                  <input
                    className="mc-mono-input"
                    value={newEnvStrip}
                    placeholder="如 GITHUB_TOKEN"
                    onChange={e => setNewEnvStrip(e.target.value)}
                    spellCheck={false}
                  />
                  <button type="submit" className="settings-btn" disabled={saving || !newEnvStrip.trim()}>
                    添加
                  </button>
                </form>
                {cfg.extraStrippedEnvKeys.length > 0 && (
                  <div className="sec-rule-list" style={{ marginTop: 8 }}>
                    {cfg.extraStrippedEnvKeys.map(k => (
                      <div key={k} className="sec-rule-chip deny">
                        <code>{k}</code>
                        <button type="button" disabled={saving} onClick={() => void removeListField('extraStrippedEnvKeys', k)}>
                          ×
                        </button>
                      </div>
                    ))}
                  </div>
                )}
              </div>

              <div>
                <div className="mc-sublist-title" style={{ marginBottom: 6 }}>透传白名单（覆盖默认 AI 键剥离）</div>
                <form
                  className="sec-inline-form"
                  onSubmit={e => {
                    e.preventDefault()
                    void appendListField('envPassthroughAllowlist', newEnvPass, () => setNewEnvPass(''))
                  }}
                >
                  <input
                    className="mc-mono-input"
                    value={newEnvPass}
                    placeholder="如 OPENAI_API_KEY"
                    onChange={e => setNewEnvPass(e.target.value)}
                    spellCheck={false}
                  />
                  <button type="submit" className="settings-btn" disabled={saving || !newEnvPass.trim()}>
                    放行
                  </button>
                </form>
                {cfg.envPassthroughAllowlist.length > 0 && (
                  <div className="sec-rule-list" style={{ marginTop: 8 }}>
                    {cfg.envPassthroughAllowlist.map(k => (
                      <div key={k} className="sec-rule-chip allow">
                        <code>{k}</code>
                        <button type="button" disabled={saving} onClick={() => void removeListField('envPassthroughAllowlist', k)}>
                          ×
                        </button>
                      </div>
                    ))}
                  </div>
                )}
              </div>
            </div>
          </div>
        </div>
      )}
    </section>
  )
}
