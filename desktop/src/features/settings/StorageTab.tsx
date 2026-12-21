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
    <section className="settings-section">
      <div className="provider-header">
        <div>
          <h3>存储位置</h3>
          <p className="provider-desc">
            Mutark 默认使用自己独立的 <code>.mutark</code> 目录，不与 Claude Code 共用技能目录。保存后自动创建目录并立即生效。
          </p>
        </div>
      </div>

      <div className="settings-field">
        <span>技能目录（Skills）</span>
        <input
          className="settings-input"
          value={skillsDir}
          onChange={e => setSkillsDir(e.target.value)}
          placeholder={snapshot?.defaults.skillsDir ?? '~/.mutark/skills'}
        />
        <small className="provider-desc">默认：{snapshot?.defaults.skillsDir ?? '~/.mutark/skills'}</small>
      </div>

      <div className="settings-field">
        <span>插件目录（Plugins）</span>
        <input
          className="settings-input"
          value={pluginsDir}
          onChange={e => setPluginsDir(e.target.value)}
          placeholder={snapshot?.defaults.pluginsDir ?? '~/.mutark/plugins'}
        />
        <small className="provider-desc">默认：{snapshot?.defaults.pluginsDir ?? '~/.mutark/plugins'}</small>
      </div>

      <div className="settings-field">
        <span>MCP 配置文件（mcp.json）</span>
        <input
          className="settings-input"
          value={mcpConfigPath}
          onChange={e => setMcpConfigPath(e.target.value)}
          placeholder={snapshot?.defaults.mcpConfigPath ?? '~/.mutark/mcp.json'}
        />
        <small className="provider-desc">默认：{snapshot?.defaults.mcpConfigPath ?? '~/.mutark/mcp.json'}</small>
      </div>

      <div className="settings-field">
        <label style={{ display: 'flex', alignItems: 'center', gap: 8, cursor: 'pointer' }}>
          <input
            type="checkbox"
            checked={includeExternalSkills}
            onChange={e => setIncludeExternalSkills(e.target.checked)}
          />
          <span>额外扫描外部 ~/.claude/skills 与 ~/.agents/skills（默认关闭）</span>
        </label>
        <small className="provider-desc">
          关闭时 Mutark 仅读取自有技能目录、项目级 <code>.mutark/skills</code> 与插件自带技能。
        </small>
      </div>

      {status && (
        <div
          className="settings-note"
          style={{ color: status.ok ? 'var(--success, #16a34a)' : 'var(--danger, #dc2626)', marginTop: 8 }}
        >
          {status.text}
        </div>
      )}

      <div style={{ display: 'flex', gap: 8, marginTop: 14 }}>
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
