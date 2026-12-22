/**
 * 设置 → 存储路径：管理 Mutark 独立的 skills / plugins / mcp.json 存放位置，
 * 以及是否兼容扫描外部 ~/.claude/skills / ~/.agents/skills。
 */

import { useEffect, useState } from 'react'
import { fetchStoragePaths, saveStoragePathsApi, type StoragePathsSnapshot } from '../../api/client'

export function StorageTab({ baseUrl }: { baseUrl: string }) {
  const [snapshot, setSnapshot] = useState<StoragePathsSnapshot | null>(null)
  const [skillsDir, setSkillsDir] = useState('')
  const [pluginsDir, setPluginsDir] = useState('')
  const [mcpConfigPath, setMcpConfigPath] = useState('')
  const [includeExternalSkills, setIncludeExternalSkills] = useState(false)
  const [saving, setSaving] = useState(false)
  const [status, setStatus] = useState<{ ok: boolean; text: string } | null>(null)

  useEffect(() => {
    if (!baseUrl) return
    let cancelled = false
    fetchStoragePaths(baseUrl)
      .then(data => {
        if (cancelled) return
        setSnapshot(data)
        setSkillsDir(data.skillsDir)
        setPluginsDir(data.pluginsDir)
        setMcpConfigPath(data.mcpConfigPath)
        setIncludeExternalSkills(data.includeExternalSkills)
      })
      .catch(err => {
        if (!cancelled) setStatus({ ok: false, text: err instanceof Error ? err.message : '读取失败' })
      })
    return () => {
      cancelled = true
    }
  }, [baseUrl])

  const handleSave = async () => {
    if (!baseUrl) return
    setSaving(true)
    setStatus(null)
    try {
      const updated = await saveStoragePathsApi(baseUrl, {
        skillsDir: skillsDir.trim(),
        pluginsDir: pluginsDir.trim(),
        mcpConfigPath: mcpConfigPath.trim(),
        includeExternalSkills,
      })
      setSnapshot(updated)
      setSkillsDir(updated.skillsDir)
      setPluginsDir(updated.pluginsDir)
      setMcpConfigPath(updated.mcpConfigPath)
      setIncludeExternalSkills(updated.includeExternalSkills)
      setStatus({ ok: true, text: '已保存并热重载技能、插件与 MCP 配置' })
    } catch (err) {
      setStatus({ ok: false, text: err instanceof Error ? err.message : '保存失败' })
    } finally {
      setSaving(false)
    }
  }

  const handleReset = () => {
    if (!snapshot) return
    setSkillsDir(snapshot.defaults.skillsDir)
    setPluginsDir(snapshot.defaults.pluginsDir)
    setMcpConfigPath(snapshot.defaults.mcpConfigPath)
    setIncludeExternalSkills(false)
    setStatus(null)
  }

  return (
    <section className="settings-section cu-section">
      <div className="skill-header">
        <div>
          <h3>存储位置</h3>
          <p className="provider-desc">
            Mutark 默认使用自己独立的 <code>.mutark</code> 目录，不与 Claude Code 共用技能目录。保存后自动创建目录并立即生效。
          </p>
        </div>
      </div>

      <div className="cu-card cu-card-pad">
        <div className="cu-field">
          <div className="cu-row-title">技能目录（Skills）</div>
          <input
            className="settings-input"
            value={skillsDir}
            onChange={e => setSkillsDir(e.target.value)}
            placeholder={snapshot?.defaults.skillsDir ?? '~/.mutark/skills'}
          />
          <div className="cu-row-desc">默认：{snapshot?.defaults.skillsDir ?? '~/.mutark/skills'}</div>
        </div>

        <div className="cu-field">
          <div className="cu-row-title">插件目录（Plugins）</div>
          <input
            className="settings-input"
            value={pluginsDir}
            onChange={e => setPluginsDir(e.target.value)}
            placeholder={snapshot?.defaults.pluginsDir ?? '~/.mutark/plugins'}
          />
          <div className="cu-row-desc">默认：{snapshot?.defaults.pluginsDir ?? '~/.mutark/plugins'}</div>
        </div>

        <div className="cu-field">
          <div className="cu-row-title">MCP 配置文件（mcp.json）</div>
          <input
            className="settings-input"
            value={mcpConfigPath}
            onChange={e => setMcpConfigPath(e.target.value)}
            placeholder={snapshot?.defaults.mcpConfigPath ?? '~/.mutark/mcp.json'}
          />
          <div className="cu-row-desc">默认：{snapshot?.defaults.mcpConfigPath ?? '~/.mutark/mcp.json'}</div>
        </div>
      </div>

      <div className="cu-card">
        <div className="cu-row">
          <div className="cu-row-main">
            <div className="cu-row-title">额外扫描外部技能目录</div>
            <div className="cu-row-desc">
              开启后同时扫描 <code>~/.claude/skills</code> 与 <code>~/.agents/skills</code>；关闭时仅读取 Mutark 自有技能目录、项目级 <code>.mutark/skills</code> 与插件自带技能（默认关闭）。
            </div>
          </div>
          <label className="skill-toggle">
            <input
              type="checkbox"
              checked={includeExternalSkills}
              onChange={e => setIncludeExternalSkills(e.target.checked)}
            />
            <span className="skill-toggle-track">
              <span className="skill-toggle-thumb" />
            </span>
          </label>
        </div>
      </div>

      {status && (
        <div className={`settings-probe ${status.ok ? 'ok' : 'err'}`}>
          {status.ok ? '✓ ' : '✗ '}
          {status.text}
        </div>
      )}

      <div style={{ display: 'flex', gap: 8 }}>
        <button className="settings-btn primary" onClick={() => void handleSave()} disabled={saving || !baseUrl}>
          {saving ? '保存中…' : '保存并生效'}
        </button>
        <button className="settings-btn" onClick={handleReset} disabled={saving || !snapshot}>
          恢复默认
        </button>
      </div>
    </section>
  )
}
