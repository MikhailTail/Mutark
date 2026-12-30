import { useEffect, useMemo, useState } from 'react'
import type { Lang } from './types'
import {
  BASE_PATH,
  FLAT_NAV_ITEMS,
  GITHUB_RELEASES,
  GITHUB_REPO,
  NAV_GROUPS,
  TOP_TABS,
  UI_STRINGS,
  t,
} from './data/nav'
import { DOC_PAGES } from './data/docsContent'
import { OverviewPage, getOverviewMarkdown, getOverviewToc } from './components/OverviewPage'
import { DocArticle, docPageToMarkdown, getDocToc } from './components/DocArticle'
import { SearchModal } from './components/SearchModal'
import {
  IconArrowLeft,
  IconArrowRight,
  IconCheck,
  IconChevronRight,
  IconClose,
  IconCopy,
  IconDownload,
  IconExternal,
  IconGlobe,
  IconMenu,
  IconMoon,
  IconSearch,
  IconSun,
} from './components/Icons'

const VALID_IDS = new Set(FLAT_NAV_ITEMS.map((i) => i.id))

function parsePageFromPath(pathname: string): string {
  const clean = pathname
    .replace(new RegExp(`^${BASE_PATH}/?`), '')
    .replace(/\/+$/, '')
    .replace(/^index\.html$/, '')
  if (!clean || clean === 'overview') return 'overview'
  return VALID_IDS.has(clean) ? clean : 'overview'
}

function pageToUrl(pageId: string): string {
  return pageId === 'overview' ? `${BASE_PATH}/` : `${BASE_PATH}/${pageId}/`
}

export function App() {
  const [pageId, setPageId] = useState<string>(() => parsePageFromPath(window.location.pathname))
  const [lang, setLang] = useState<Lang>(() => {
    try {
      const saved = localStorage.getItem('mutark.docs.lang')
      if (saved === 'en' || saved === 'zh') return saved
    } catch {
      /* ignore */
    }
    return 'zh'
  })
  const [theme, setTheme] = useState<'light' | 'dark'>(() => {
    return document.documentElement.getAttribute('data-theme') === 'dark' ? 'dark' : 'light'
  })
  const [showBanner, setShowBanner] = useState(true)
  const [searchOpen, setSearchOpen] = useState(false)
  const [mobileMenuOpen, setMobileMenuOpen] = useState(false)
  const [copiedMd, setCopiedMd] = useState(false)
  const [activeHeading, setActiveHeading] = useState<string>('')

  const activeNavItem = FLAT_NAV_ITEMS.find((i) => i.id === pageId) || FLAT_NAV_ITEMS[0]
  const activeDoc = pageId === 'overview' ? null : DOC_PAGES[pageId]

  const toc = useMemo(
    () => (activeDoc ? getDocToc(activeDoc, lang) : getOverviewToc(lang)),
    [activeDoc, lang],
  )

  const navigate = (nextId: string, sectionId?: string) => {
    const safeId = VALID_IDS.has(nextId) ? nextId : 'overview'
    setPageId(safeId)
    setMobileMenuOpen(false)
    const targetUrl = pageToUrl(safeId) + (sectionId ? `#${sectionId}` : '')
    if (window.location.pathname + window.location.hash !== targetUrl) {
      window.history.pushState({ pageId: safeId }, '', targetUrl)
    }
    if (sectionId) {
      requestAnimationFrame(() => {
        document.getElementById(sectionId)?.scrollIntoView({ behavior: 'smooth', block: 'start' })
      })
    } else {
      window.scrollTo({ top: 0, behavior: 'auto' })
    }
  }

  // Sync browser back/forward
  useEffect(() => {
    const onPop = () => setPageId(parsePageFromPath(window.location.pathname))
    window.addEventListener('popstate', onPop)
    return () => window.removeEventListener('popstate', onPop)
  }, [])

  // Sync document title & lang attribute
  useEffect(() => {
    document.documentElement.lang = lang === 'zh' ? 'zh-CN' : 'en'
    const pageTitle = activeDoc
      ? t(activeDoc.title, lang)
      : lang === 'zh'
        ? '选择您的 Mutark'
        : 'Choose your Mutark'
    document.title = `${pageTitle} — Mutark Docs`
  }, [activeDoc, lang])

  // Keyboard shortcut ⌘K / Ctrl+K
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'k') {
        e.preventDefault()
        setSearchOpen((prev) => !prev)
      }
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [])

  // Scroll-spy for right-hand TOC
  useEffect(() => {
    if (toc.length === 0) return
    setActiveHeading(toc[0].id)
    const onScroll = () => {
      let current = toc[0].id
      for (const item of toc) {
        const el = document.getElementById(item.id)
        if (el && el.getBoundingClientRect().top <= 160) {
          current = item.id
        }
      }
      setActiveHeading(current)
    }
    window.addEventListener('scroll', onScroll, { passive: true })
    return () => window.removeEventListener('scroll', onScroll)
  }, [toc, pageId])

  const toggleTheme = () => {
    const next = theme === 'dark' ? 'light' : 'dark'
    setTheme(next)
    document.documentElement.setAttribute('data-theme', next)
    try {
      localStorage.setItem('mutark.docs.theme', next)
    } catch {
      /* ignore */
    }
  }

  const toggleLang = () => {
    const next: Lang = lang === 'zh' ? 'en' : 'zh'
    setLang(next)
    try {
      localStorage.setItem('mutark.docs.lang', next)
    } catch {
      /* ignore */
    }
  }

  const handleCopyMarkdown = async () => {
    const md = activeDoc ? docPageToMarkdown(activeDoc, lang) : getOverviewMarkdown(lang)
    try {
      await navigator.clipboard.writeText(md)
      setCopiedMd(true)
      window.setTimeout(() => setCopiedMd(false), 1800)
    } catch {
      /* ignore */
    }
  }

  const currentIdx = FLAT_NAV_ITEMS.findIndex((i) => i.id === pageId)
  const prevItem = currentIdx > 0 ? FLAT_NAV_ITEMS[currentIdx - 1] : null
  const nextItem = currentIdx >= 0 && currentIdx < FLAT_NAV_ITEMS.length - 1 ? FLAT_NAV_ITEMS[currentIdx + 1] : null

  const sidebarContent = (
    <nav aria-label={lang === 'zh' ? '文档目录' : 'Documentation navigation'}>
      {NAV_GROUPS.map((group) => (
        <div key={group.title.en} className="docs-nav-group">
          <div className="docs-nav-group-title">{t(group.title, lang)}</div>
          {group.items.map((item) => (
            <button
              key={item.id}
              type="button"
              className={`docs-nav-item${pageId === item.id ? ' active' : ''}`}
              onClick={() => navigate(item.id)}
            >
              <span>{t(item.label, lang)}</span>
              {item.badge && <span className="docs-nav-badge">{t(item.badge, lang)}</span>}
            </button>
          ))}
        </div>
      ))}
    </nav>
  )

  return (
    <>
      {showBanner && (
        <div className="docs-banner">
          <span className="docs-banner-tag">{t(UI_STRINGS.bannerTag, lang)}</span>
          <span>{t(UI_STRINGS.bannerText, lang)}</span>
          <a
            href={pageToUrl('changelog')}
            className="docs-banner-link"
            onClick={(e) => {
              e.preventDefault()
              navigate('changelog')
            }}
          >
            {t(UI_STRINGS.bannerLink, lang)} <IconArrowRight size={13} />
          </a>
          <button
            type="button"
            className="docs-banner-close"
            aria-label="Close banner"
            onClick={() => setShowBanner(false)}
          >
            <IconClose size={14} />
          </button>
        </div>
      )}

      {/* Double-Tier Sticky Header */}
      <header className="docs-header">
        <div className="docs-header-top">
          <button
            type="button"
            className="docs-icon-btn docs-menu-btn"
            aria-label={lang === 'zh' ? '打开导航菜单' : 'Open menu'}
            onClick={() => setMobileMenuOpen(true)}
          >
            <IconMenu size={18} />
          </button>

          <a
            href={`${BASE_PATH}/`}
            className="docs-brand"
            onClick={(e) => {
              e.preventDefault()
              navigate('overview')
            }}
          >
            <img src={`${BASE_PATH}/icon.png`} alt="Mutark" />
            <span>Mutark</span>
            <span className="docs-brand-sub">Docs</span>
          </a>

          <button
            type="button"
            className="docs-search-btn"
            onClick={() => setSearchOpen(true)}
            aria-label={t(UI_STRINGS.searchShort, lang)}
          >
            <IconSearch size={15} />
            <span className="docs-search-label">{t(UI_STRINGS.searchShort, lang)}</span>
            <kbd className="docs-search-kbd">⌘K</kbd>
          </button>

          <div className="docs-header-actions">
            <a href={GITHUB_REPO} target="_blank" rel="noreferrer" className="docs-nav-ext">
              GitHub <IconExternal size={12} />
            </a>
            <a href={GITHUB_RELEASES} target="_blank" rel="noreferrer" className="docs-download-btn">
              <span>{t(UI_STRINGS.download, lang)}</span>
              <IconDownload size={14} />
            </a>
            <button
              type="button"
              className="docs-icon-btn"
              onClick={toggleTheme}
              title={theme === 'dark' ? 'Switch to light mode' : 'Switch to dark mode'}
              aria-label={theme === 'dark' ? 'Switch to light mode' : 'Switch to dark mode'}
            >
              {theme === 'dark' ? <IconSun size={16} /> : <IconMoon size={16} />}
            </button>
            <button
              type="button"
              className="docs-icon-btn"
              onClick={toggleLang}
              title={lang === 'zh' ? 'Switch to English' : '切换为简体中文'}
            >
              <IconGlobe size={15} />
              <span>{lang === 'zh' ? 'ZH-CN' : 'EN'}</span>
            </button>
          </div>
        </div>

        <div className="docs-header-tabs">
          <div className="docs-tab-list" role="tablist">
            {TOP_TABS.filter((tab) => tab.id !== 'changelog').map((tab) => (
              <button
                key={tab.id}
                type="button"
                role="tab"
                aria-selected={activeNavItem.topTab === tab.id}
                className={`docs-top-tab${activeNavItem.topTab === tab.id ? ' active' : ''}`}
                onClick={() => navigate(tab.defaultPage)}
              >
                {t(tab.label, lang)}
              </button>
            ))}
          </div>
          <div className="docs-tab-right">
            <button
              type="button"
              className={`docs-top-tab${activeNavItem.topTab === 'changelog' ? ' active' : ''}`}
              onClick={() => navigate('changelog')}
            >
              {lang === 'zh' ? '更新日志' : 'Changelog'}
            </button>
            <a
              href={`${GITHUB_REPO}/issues`}
              target="_blank"
              rel="noreferrer"
              className="docs-top-tab"
              style={{ textDecoration: 'none' }}
            >
              Issues <IconExternal size={12} style={{ marginLeft: 4 }} />
            </a>
          </div>
        </div>
      </header>

      {/* 3-Column Documentation Layout */}
      <div className="docs-shell">
        <aside className="docs-sidebar">{sidebarContent}</aside>

        <main className="docs-main">
          <div className="docs-top-meta">
            <div className="docs-breadcrumb">
              <span>{activeDoc ? t(activeDoc.breadcrumb, lang) : lang === 'zh' ? '快速入门' : 'Get Started'}</span>
              <IconChevronRight size={13} />
              <span style={{ color: 'var(--ink)' }}>{t(activeNavItem.label, lang)}</span>
            </div>
            <button type="button" className="docs-copy-md" onClick={handleCopyMarkdown}>
              {copiedMd ? <IconCheck size={13} /> : <IconCopy size={13} />}
              <span>{copiedMd ? t(UI_STRINGS.copied, lang) : t(UI_STRINGS.copyMd, lang)}</span>
            </button>
          </div>

          {activeDoc ? (
            <DocArticle page={activeDoc} lang={lang} onNavigate={navigate} />
          ) : (
            <OverviewPage lang={lang} onNavigate={navigate} />
          )}

          {/* Prev / Next Navigation */}
          <nav className="docs-pager" aria-label="Pagination">
            {prevItem ? (
              <button type="button" className="docs-pager-btn" onClick={() => navigate(prevItem.id)}>
                <span className="docs-pager-dir">
                  <IconArrowLeft size={13} /> {t(UI_STRINGS.prevPage, lang)}
                </span>
                <span className="docs-pager-title">{t(prevItem.label, lang)}</span>
              </button>
            ) : (
              <div />
            )}
            {nextItem ? (
              <button type="button" className="docs-pager-btn next" onClick={() => navigate(nextItem.id)}>
                <span className="docs-pager-dir">
                  {t(UI_STRINGS.nextPage, lang)} <IconArrowRight size={13} />
                </span>
                <span className="docs-pager-title">{t(nextItem.label, lang)}</span>
              </button>
            ) : (
              <div />
            )}
          </nav>

          <footer className="docs-footer">
            <span>{t(UI_STRINGS.footerLeft, lang)}</span>
            <span>
              <a href={GITHUB_REPO} target="_blank" rel="noreferrer">
                github.com/MikhailTail/Mutark
              </a>
            </span>
          </footer>
        </main>

        {/* Right Sticky Table of Contents */}
        <aside className="docs-toc" aria-label={t(UI_STRINGS.onThisPage, lang)}>
          <div className="docs-toc-title">{t(UI_STRINGS.onThisPage, lang)}</div>
          <ul className="docs-toc-list">
            {toc.map((item) => (
              <li key={item.id}>
                <a
                  href={`#${item.id}`}
                  className={`docs-toc-link${activeHeading === item.id ? ' active' : ''}${item.level === 3 ? ' lvl-3' : ''}`}
                  onClick={(e) => {
                    e.preventDefault()
                    document.getElementById(item.id)?.scrollIntoView({ behavior: 'smooth', block: 'start' })
                    setActiveHeading(item.id)
                  }}
                >
                  {item.label}
                </a>
              </li>
            ))}
          </ul>
        </aside>
      </div>

      {/* Mobile Navigation Drawer */}
      {mobileMenuOpen && (
        <div className="docs-drawer-backdrop" onClick={() => setMobileMenuOpen(false)}>
          <div className="docs-drawer" onClick={(e) => e.stopPropagation()}>
            <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: 14 }}>
              <span style={{ fontWeight: 600, color: 'var(--ink)' }}>Mutark Docs</span>
              <button type="button" className="docs-icon-btn" onClick={() => setMobileMenuOpen(false)}>
                <IconClose size={16} />
              </button>
            </div>
            {sidebarContent}
          </div>
        </div>
      )}

      <SearchModal open={searchOpen} lang={lang} onClose={() => setSearchOpen(false)} onSelect={navigate} />
    </>
  )
}
