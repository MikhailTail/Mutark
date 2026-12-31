import type { ReactNode } from 'react'
import type { DocBlock, DocPageData, Lang, TocItem } from '../types'
import { t } from '../data/nav'
import { CodeBlock } from './CodeBlock'
import { ArchDiagram } from './ArchDiagrams'
import { IconArrowRight, IconExternal } from './Icons'

/** Render inline **bold** and `code` spans cleanly without raw HTML injection */
function renderInline(raw: string): ReactNode[] {
  const parts = raw.split(/(\*\*[^*]+\*\*|`[^`]+`)/g)
  return parts.map((part, i) => {
    if (part.startsWith('**') && part.endsWith('**')) {
      return <strong key={i} style={{ color: 'var(--ink)', fontWeight: 600 }}>{part.slice(2, -2)}</strong>
    }
    if (part.startsWith('`') && part.endsWith('`')) {
      return <code key={i} className="docs-inline-code">{part.slice(1, -1)}</code>
    }
    return <span key={i}>{part}</span>
  })
}

export function getDocToc(page: DocPageData, lang: Lang): TocItem[] {
  return page.sections.map((s) => ({ id: s.id, label: t(s.title, lang) }))
}

export function docPageToMarkdown(page: DocPageData, lang: Lang): string {
  const lines: string[] = [`# ${t(page.title, lang)}`, '', t(page.lead, lang), '']
  for (const sec of page.sections) {
    lines.push(`## ${t(sec.title, lang)}`, '')
    for (const block of sec.blocks) {
      if (block.type === 'p') {
        lines.push(t(block.text, lang), '')
      } else if (block.type === 'callout') {
        lines.push(`> **${t(block.title, lang)}**: ${t(block.text, lang)}`, '')
      } else if (block.type === 'code') {
        lines.push(`\`\`\`${block.lang || ''}`, block.code, '```', '')
      } else if (block.type === 'diagram') {
        lines.push(`### ${t(block.title, lang)}`, '', '```mermaid', block.mermaid, '```', '', `_${t(block.caption, lang)}_`, '')
      } else if (block.type === 'list') {
        block.items.forEach((item, idx) => {
          lines.push(`${block.ordered ? `${idx + 1}.` : '-'} ${t(item, lang)}`)
        })
        lines.push('')
      } else if (block.type === 'steps') {
        block.items.forEach((step, idx) => {
          lines.push(`${idx + 1}. **${t(step.title, lang)}** — ${t(step.desc, lang)}`)
        })
        lines.push('')
      } else if (block.type === 'table') {
        lines.push(`| ${block.headers.map((h) => t(h, lang)).join(' | ')} |`)
        lines.push(`| ${block.headers.map(() => '---').join(' | ')} |`)
        for (const row of block.rows) {
          const cells = row.map((c) => ('code' in c ? `\`${c.code}\`` : t(c, lang)))
          lines.push(`| ${cells.join(' | ')} |`)
        }
        lines.push('')
      } else if (block.type === 'cards') {
        for (const item of block.items) {
          lines.push(`- **${t(item.title, lang)}**: ${t(item.desc, lang)}`)
        }
        lines.push('')
      }
    }
  }
  return lines.join('\n')
}

interface DocArticleProps {
  page: DocPageData
  lang: Lang
  onNavigate: (pageId: string) => void
}

export function DocArticle({ page, lang, onNavigate }: DocArticleProps) {
  const renderBlock = (block: DocBlock, idx: number) => {
    switch (block.type) {
      case 'p':
        return <p key={idx} style={{ margin: '0 0 14px' }}>{renderInline(t(block.text, lang))}</p>
      case 'callout':
        return (
          <div key={idx} className={`docs-callout ${block.tone}`}>
            <div className="docs-callout-title">{t(block.title, lang)}</div>
            <div>{renderInline(t(block.text, lang))}</div>
          </div>
        )
      case 'code':
        return <CodeBlock key={idx} code={block.code} lang={block.lang} filename={block.filename} uiLang={lang} />
      case 'diagram':
        return (
          <figure key={idx} className="docs-diagram-card">
            <div className="docs-diagram-head">
              <span>{t(block.title, lang)}</span>
              <span className="docs-diagram-badge">{block.id === 'agent-loop' ? 'Flowchart' : 'Architecture'}</span>
            </div>
            <div className="docs-diagram-scroll">
              <ArchDiagram id={block.id} lang={lang} />
            </div>
            <figcaption className="docs-diagram-caption">{t(block.caption, lang)}</figcaption>
          </figure>
        )
      case 'list': {
        const Tag = block.ordered ? 'ol' : 'ul'
        return (
          <Tag key={idx} className="docs-list">
            {block.items.map((item, i) => (
              <li key={i}>{renderInline(t(item, lang))}</li>
            ))}
          </Tag>
        )
      }
      case 'steps':
        return (
          <div key={idx} className="docs-steps">
            {block.items.map((step, i) => (
              <div key={i} className="docs-step">
                <span className="docs-step-num">{i + 1}</span>
                <div style={{ flex: 1, minWidth: 0 }}>
                  <div style={{ fontWeight: 600, color: 'var(--ink)', marginBottom: 4 }}>{t(step.title, lang)}</div>
                  <div style={{ fontSize: 14 }}>{renderInline(t(step.desc, lang))}</div>
                  {step.code && <CodeBlock code={step.code} lang="bash" uiLang={lang} />}
                </div>
              </div>
            ))}
          </div>
        )
      case 'table':
        return (
          <div key={idx} className="docs-table-wrap">
            <table className={block.headers.length >= 4 ? 'docs-table cols-5' : 'docs-table'}>
              <thead>
                <tr>
                  {block.headers.map((h, i) => (
                    <th key={i}>{t(h, lang)}</th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {block.rows.map((row, ri) => (
                  <tr key={ri}>
                    {row.map((cell, ci) => (
                      <td key={ci}>
                        {'code' in cell ? <code>{cell.code}</code> : renderInline(t(cell, lang))}
                      </td>
                    ))}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )
      case 'cards':
        return (
          <div key={idx} className="scenario-grid" style={{ marginTop: 12 }}>
            {block.items.map((item, i) => {
              const content = (
                <>
                  <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 8 }}>
                    <span className="scenario-title">{t(item.title, lang)}</span>
                    {item.tag && <span className="cap-badge">{t(item.tag, lang)}</span>}
                  </div>
                  <span className="scenario-desc">{renderInline(t(item.desc, lang))}</span>
                  {(item.to || item.href) && (
                    <span className="scenario-foot">
                      {lang === 'zh' ? '查看详情' : 'Learn more'}
                      {item.href ? <IconExternal size={12} /> : <IconArrowRight size={13} />}
                    </span>
                  )}
                </>
              )
              if (item.to) {
                return (
                  <button key={i} type="button" className="scenario-card" onClick={() => onNavigate(item.to!)}>
                    {content}
                  </button>
                )
              }
              if (item.href) {
                return (
                  <a key={i} href={item.href} target="_blank" rel="noreferrer" className="scenario-card" style={{ textDecoration: 'none' }}>
                    {content}
                  </a>
                )
              }
              return (
                <div key={i} className="scenario-card" style={{ cursor: 'default' }}>
                  {content}
                </div>
              )
            })}
          </div>
        )
    }
  }

  return (
    <article>
      <h1 className="docs-h1">{t(page.title, lang)}</h1>
      <p className="docs-lead">{renderInline(t(page.lead, lang))}</p>

      {page.sections.map((sec) => (
        <section key={sec.id} className="docs-section">
          <h2 id={sec.id} className="docs-h2">
            {t(sec.title, lang)}
          </h2>
          {sec.blocks.map((b, i) => renderBlock(b, i))}
        </section>
      ))}
    </article>
  )
}
