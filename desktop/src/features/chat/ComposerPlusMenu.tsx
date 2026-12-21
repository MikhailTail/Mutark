/**
 * ComposerPlusMenu —— 输入框左下角 "+" 按钮弹出的菜单（cc-haha 风格）
 *
 * 结构：
 *   顶部：搜索框（搜索技能、连接器、文件…）+ Esc 键帽
 *   分区「给这次任务用」：添加文件或图片 + 搜索命中的技能
 *   分区「连接器」：已支持的连接器真实开关（调用 pluginStore enable/disable/prepare）
 *   底部分隔线 + 「斜杠命令」+ / 键帽
 */

import { useEffect, useMemo, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import { useSkillStore } from '../../stores/skillStore'
import { usePluginStore } from '../../stores/pluginStore'
import { useComputerUseStore } from '../../stores/computerUseStore'
import { useBrowserUseStore } from '../../stores/browserUseStore'
import { IconGlobe, IconMonitor, IconPaperclip, IconPlug, IconPlus, IconSearch, IconSkill } from '../../components/icons'

export function ComposerPlusMenu({
  disabled,
  baseUrl,
  cwd,
  onAddFiles,
  onPickSkill,
  onTriggerSlash,
}: {
  disabled?: boolean
  baseUrl?: string
  cwd?: string
  onAddFiles: () => void
  onPickSkill: (name: string) => void
  onTriggerSlash: () => void
}) {
  const [open, setOpen] = useState(false)
  const [query, setQuery] = useState('')
  const [busyId, setBusyId] = useState<string | null>(null)
  const triggerRef = useRef<HTMLButtonElement | null>(null)
  const menuRef = useRef<HTMLDivElement | null>(null)
  const searchRef = useRef<HTMLInputElement | null>(null)
  const [pos, setPos] = useState<{ left: number; top?: number; bottom?: number } | null>(null)

  const skills = useSkillStore(s => s.skills)
  const connectors = usePluginStore(s => s.connectors)
  const cuConfig = useComputerUseStore(s => s.config)
  const cuSupported = useComputerUseStore(s => s.supported)
  const cuSaving = useComputerUseStore(s => s.saving)
  const buConfig = useBrowserUseStore(s => s.config)
  const buSaving = useBrowserUseStore(s => s.saving)

  // 打开时按需加载技能、连接器、浏览器操控与操作电脑状态
  useEffect(() => {
    if (!open || !baseUrl) return
    const sk = useSkillStore.getState()
    if (!sk.loaded || (cwd !== undefined && sk.cwd !== cwd)) {
      void sk.load(baseUrl, cwd ?? '')
    }
    const pl = usePluginStore.getState()
    if (!pl.loaded) {
      void pl.load(baseUrl)
    }
    const bu = useBrowserUseStore.getState()
    if (!bu.loaded || bu.baseUrl !== baseUrl) {
      void bu.load(baseUrl)
    }
    const cu = useComputerUseStore.getState()
    if (!cu.loaded || cu.baseUrl !== baseUrl) {
      void cu.load(baseUrl)
    }
  }, [open, baseUrl, cwd])

  // 计算浮层位置（默认在 + 按钮上方弹出，空间不足则向下）
  const updatePos = () => {
    if (!triggerRef.current) return
    const r = triggerRef.current.getBoundingClientRect()
    const menuWidth = 300
    const estHeight = 320
    const openUp = r.top - estHeight > 12 || r.top > window.innerHeight - r.bottom
    setPos({
      left: Math.max(8, Math.min(r.left, window.innerWidth - menuWidth - 8)),
      ...(openUp ? { bottom: window.innerHeight - r.top + 8 } : { top: r.bottom + 8 }),
    })
  }

  useEffect(() => {
    if (!open) return
    updatePos()
    setQuery('')
    const raf = requestAnimationFrame(() => searchRef.current?.focus())

    const onDown = (e: MouseEvent) => {
      const t = e.target as Node
      if (triggerRef.current?.contains(t) || menuRef.current?.contains(t)) return
      setOpen(false)
    }
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        e.preventDefault()
        setOpen(false)
      }
    }
    const onResize = () => updatePos()

    document.addEventListener('mousedown', onDown)
    document.addEventListener('keydown', onKey)
    window.addEventListener('resize', onResize)
    return () => {
      cancelAnimationFrame(raf)
      document.removeEventListener('mousedown', onDown)
      document.removeEventListener('keydown', onKey)
      window.removeEventListener('resize', onResize)
    }
  }, [open])

  const q = query.trim().toLowerCase()

  const showAddFiles =
    !q || '添加文件或图片'.includes(q) || '文件'.includes(q) || '图片'.includes(q) || '附件'.includes(q) || 'file'.includes(q) || 'image'.includes(q)

  const showSlash =
    !q || '斜杠命令'.includes(q) || '命令'.includes(q) || '技能'.includes(q) || 'slash'.includes(q) || q === '/'

  const matchedSkills = useMemo(() => {
    if (!q) return []
    return skills
      .filter(
        s =>
          s.enabled &&
          s.userInvocable &&
          (s.name.toLowerCase().includes(q) ||
            (s.description && s.description.toLowerCase().includes(q)) ||
            (s.whenToUse && s.whenToUse.toLowerCase().includes(q))),
      )
      .slice(0, 6)
  }, [q, skills])

  const visibleConnectors = useMemo(() => {
    const supported = connectors.filter(c => c.supported)
    if (!q) return supported.slice(0, 4)
    return supported.filter(
      c =>
        c.name.toLowerCase().includes(q) ||
        c.id.toLowerCase().includes(q) ||
        c.description.toLowerCase().includes(q),
    )
  }, [q, connectors])

  const showBrowserUse =
    !q || '浏览器操控'.includes(q) || '浏览器'.includes(q) || '网页'.includes(q) || 'browser'.includes(q) || 'cdp'.includes(q)

  const showComputerUse =
    !q || '操作电脑'.includes(q) || '电脑'.includes(q) || '桌面'.includes(q) || '截屏'.includes(q) || 'computer'.includes(q)

  const hasTaskSection = showAddFiles || matchedSkills.length > 0
  const hasRunSection = showBrowserUse || showComputerUse || visibleConnectors.length > 0
  const hasAnyResult = hasTaskSection || hasRunSection || showSlash

  const toggleConnector = async (connectorId: string) => {
    const c = connectors.find(x => x.id === connectorId)
    if (!c || busyId) return
    setBusyId(connectorId)
    try {
      const store = usePluginStore.getState()
      if (!c.installed) {
        await store.prepareConnector(c.id)
      } else if (c.installedPlugin) {
        if (c.enabled) await store.disable(c.installedPlugin)
        else await store.enable(c.installedPlugin)
      }
    } catch {
      /* 错误已写入 pluginStore.error */
    } finally {
      setBusyId(null)
    }
  }

  return (
    <>
      <button
        ref={triggerRef}
        type="button"
        className={`composer-plus-btn ${open ? 'active' : ''}`}
        title="添加文件、技能或连接器"
        aria-haspopup="menu"
        aria-expanded={open}
        disabled={disabled}
        onClick={() => setOpen(v => !v)}
      >
        <IconPlus size={16} />
      </button>

      {open &&
        pos &&
        createPortal(
          <div
            ref={menuRef}
            className="cpm-popover"
            role="menu"
            style={{
              position: 'fixed',
              left: pos.left,
              top: pos.top,
              bottom: pos.bottom,
            }}
          >
            {/* 搜索栏 */}
            <div className="cpm-search">
              <span className="cpm-search-icon">
                <IconSearch size={15} />
              </span>
              <input
                ref={searchRef}
                type="text"
                className="cpm-search-input"
                placeholder="搜索技能、连接器、文件..."
                value={query}
                onChange={e => setQuery(e.target.value)}
                onKeyDown={e => {
                  if (e.key === 'Escape') {
                    e.preventDefault()
                    setOpen(false)
                  }
                }}
              />
              <kbd className="cpm-kbd">Esc</kbd>
            </div>

            <div className="cpm-body">
              {hasTaskSection && (
                <div className="cpm-section">
                  <div className="cpm-section-title">给这次任务用</div>
                  {showAddFiles && (
                    <button
                      type="button"
                      className="cpm-row"
                      role="menuitem"
                      onClick={() => {
                        setOpen(false)
                        onAddFiles()
                      }}
                    >
                      <span className="cpm-row-icon">
                        <IconPaperclip size={16} />
                      </span>
                      <span className="cpm-row-label">添加文件或图片</span>
                    </button>
                  )}
                  {matchedSkills.map(s => (
                    <button
                      key={s.name}
                      type="button"
                      className="cpm-row"
                      role="menuitem"
                      onClick={() => {
                        setOpen(false)
                        onPickSkill(s.name)
                      }}
                    >
                      <span className="cpm-row-icon cpm-row-icon-skill">
                        <IconSkill size={15} />
                      </span>
                      <span className="cpm-row-main">
                        <span className="cpm-row-label">/{s.name}</span>
                        {(s.whenToUse || s.description) && (
                          <span className="cpm-row-desc">{s.whenToUse || s.description}</span>
                        )}
                      </span>
                    </button>
                  ))}
                </div>
              )}

              {hasRunSection && (
                <div className="cpm-section">
                  <div className="cpm-section-title">运行方式</div>
                  {showBrowserUse && (
                    <button
                      type="button"
                      className={`cpm-row cpm-row-toggle ${buSaving ? 'busy' : ''}`}
                      role="menuitemcheckbox"
                      aria-checked={buConfig.enabled}
                      disabled={buSaving || !baseUrl}
                      onClick={() => {
                        if (!baseUrl) return
                        void useBrowserUseStore.getState().toggleEnabled(baseUrl).catch(() => {})
                      }}
                      title="允许主 Agent 操控本机 Edge/Chrome 浏览器（可在设置 → 浏览器操控中细化配置）"
                    >
                      <span className="cpm-row-icon">
                        <IconGlobe size={15} />
                      </span>
                      <span className="cpm-row-label">浏览器操控</span>
                      <span className={`cpm-switch ${buConfig.enabled ? 'on' : ''}`} aria-hidden="true">
                        <span className="cpm-switch-thumb" />
                      </span>
                    </button>
                  )}
                  {showComputerUse && (
                    <button
                      type="button"
                      className={`cpm-row cpm-row-toggle ${cuSaving ? 'busy' : ''}`}
                      role="menuitemcheckbox"
                      aria-checked={cuConfig.enabled}
                      disabled={!cuSupported || cuSaving || !baseUrl}
                      onClick={() => {
                        if (!baseUrl) return
                        void useComputerUseStore.getState().toggleEnabled(baseUrl).catch(() => {})
                      }}
                      title={cuSupported ? '允许主 Agent 截屏并操作鼠标键盘（可在设置 → 操作电脑中细化权限）' : '当前平台暂不支持'}
                    >
                      <span className="cpm-row-icon">
                        <IconMonitor size={15} />
                      </span>
                      <span className="cpm-row-label">操作电脑</span>
                      <span className={`cpm-switch ${cuConfig.enabled ? 'on' : ''}`} aria-hidden="true">
                        <span className="cpm-switch-thumb" />
                      </span>
                    </button>
                  )}
                  {visibleConnectors.map(c => {
                    const isOn = !!(c.installed && c.enabled)
                    const isBusy = busyId === c.id
                    return (
                      <button
                        key={c.id}
                        type="button"
                        className={`cpm-row cpm-row-toggle ${isBusy ? 'busy' : ''}`}
                        role="menuitemcheckbox"
                        aria-checked={isOn}
                        disabled={isBusy}
                        onClick={() => void toggleConnector(c.id)}
                        title={c.description}
                      >
                        <span className="cpm-row-icon">
                          <IconPlug size={15} />
                        </span>
                        <span className="cpm-row-label">{c.name}</span>
                        <span className={`cpm-switch ${isOn ? 'on' : ''}`} aria-hidden="true">
                          <span className="cpm-switch-thumb" />
                        </span>
                      </button>
                    )
                  })}
                </div>
              )}

              {!hasAnyResult && <div className="cpm-empty">没有找到匹配项</div>}
            </div>

            {showSlash && (
              <div className="cpm-footer">
                <button
                  type="button"
                  className="cpm-row"
                  role="menuitem"
                  onClick={() => {
                    setOpen(false)
                    onTriggerSlash()
                  }}
                >
                  <span className="cpm-row-icon cpm-slash-glyph">/</span>
                  <span className="cpm-row-label">斜杠命令</span>
                  <kbd className="cpm-kbd cpm-kbd-slash">/</kbd>
                </button>
              </div>
            )}
          </div>,
          document.body,
        )}
    </>
  )
}
