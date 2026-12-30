import { useEffect, useMemo, useRef, useState } from 'react'
import type { Lang } from '../types'
import { DOC_PAGES } from '../data/docsContent'
import { FLAT_NAV_ITEMS, t, UI_STRINGS } from '../data/nav'
import { IconSearch } from './Icons'

interface SearchHit {
  pageId: string
  sectionId?: string
  title: string
  meta: string
  haystack: string
}

interface SearchModalProps {
  open: boolean
  lang: Lang
  onClose: () => void
  onSelect: (pageId: string, sectionId?: string) => void
}

export function SearchModal({ open, lang, onClose, onSelect }: SearchModalProps) {
  const [query, setQuery] = useState('')
  const [activeIdx, setActiveIdx] = useState(0)
  const inputRef = useRef<HTMLInputElement>(null)

  const index = useMemo<SearchHit[]>(() => {
    const hits: SearchHit[] = [
      {
        pageId: 'overview',
        title: lang === 'zh' ? '选择您的 Mutark（文档主页概览）' : 'Choose your Mutark (Docs Overview)',
        meta: lang === 'zh' ? '快速入门 · 桌面端 · CLI · 手机网页远程 · IM · 模型预设' : 'Get Started · Desktop · CLI · Mobile Web · IM · Models',
        haystack: 'overview 概览 选择您的 mutark desktop cli mobile web browser im swarm subagents models presets 桌面 手机 网页 浏览器 模型 对比',
      },
    ]

    for (const item of FLAT_NAV_ITEMS) {
      if (item.id === 'overview') continue
      const page = DOC_PAGES[item.id]
      if (!page) continue
      const pageTitle = t(page.title, lang)
      const crumb = t(page.breadcrumb, lang)
      hits.push({
        pageId: page.id,
        title: pageTitle,
        meta: `${crumb} · ${t(page.lead, lang).slice(0, 72)}`,
        haystack: `${page.id} ${page.title.zh} ${page.title.en} ${page.lead.zh} ${page.lead.en}`.toLowerCase(),
      })
      for (const sec of page.sections) {
        const bodyText = sec.blocks
          .map((b) => {
            if (b.type === 'p') return `${b.text.zh} ${b.text.en}`
            if (b.type === 'callout') return `${b.title.zh} ${b.text.zh} ${b.title.en} ${b.text.en}`
            if (b.type === 'code') return b.code
            if (b.type === 'list') return b.items.map((x) => `${x.zh} ${x.en}`).join(' ')
            if (b.type === 'steps') return b.items.map((x) => `${x.title.zh} ${x.desc.zh} ${x.title.en} ${x.desc.en}`).join(' ')
            return ''
          })
          .join(' ')
        hits.push({
          pageId: page.id,
          sectionId: sec.id,
          title: `${pageTitle} → ${t(sec.title, lang)}`,
          meta: crumb,
          haystack: `${page.id} ${sec.id} ${sec.title.zh} ${sec.title.en} ${bodyText}`.toLowerCase(),
        })
      }
    }
    return hits
  }, [lang])

  const results = useMemo(() => {
    const q = query.trim().toLowerCase()
    if (!q) return index.slice(0, 9)
    const terms = q.split(/\s+/).filter(Boolean)
    return index.filter((h) => terms.every((term) => h.haystack.includes(term))).slice(0, 12)
  }, [index, query])

  useEffect(() => {
    if (open) {
      setQuery('')
      setActiveIdx(0)
      requestAnimationFrame(() => inputRef.current?.focus())
    }
  }, [open])

  useEffect(() => {
    setActiveIdx(0)
  }, [query])

  if (!open) return null

  return (
    <div
      className="search-backdrop"
      role="dialog"
      aria-modal="true"
      aria-label={t(UI_STRINGS.searchShort, lang)}
      onClick={onClose}
    >
      <div className="search-dialog" onClick={(e) => e.stopPropagation()}>
        <div className="search-input-row">
          <IconSearch size={17} />
          <input
            ref={inputRef}
            className="search-input"
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            placeholder={t(UI_STRINGS.searchPlaceholder, lang)}
            onKeyDown={(e) => {
              if (e.key === 'Escape') onClose()
              else if (e.key === 'ArrowDown') {
                e.preventDefault()
                setActiveIdx((i) => Math.min(i + 1, Math.max(0, results.length - 1)))
              } else if (e.key === 'ArrowUp') {
                e.preventDefault()
                setActiveIdx((i) => Math.max(i - 1, 0))
              } else if (e.key === 'Enter' && results[activeIdx]) {
                e.preventDefault()
                const hit = results[activeIdx]
                onSelect(hit.pageId, hit.sectionId)
                onClose()
              }
            }}
          />
          <kbd className="docs-search-kbd">ESC</kbd>
        </div>
        <div className="search-results">
          {results.length === 0 ? (
            <div className="search-empty">{t(UI_STRINGS.noResults, lang)}</div>
          ) : (
            results.map((hit, i) => (
              <button
                key={`${hit.pageId}-${hit.sectionId || 'root'}`}
                type="button"
                className={`search-item${i === activeIdx ? ' active' : ''}`}
                onMouseEnter={() => setActiveIdx(i)}
                onClick={() => {
                  onSelect(hit.pageId, hit.sectionId)
                  onClose()
                }}
              >
                <span className="search-item-title">{hit.title}</span>
                <span className="search-item-meta">{hit.meta}</span>
              </button>
            ))
          )}
        </div>
      </div>
    </div>
  )
}
