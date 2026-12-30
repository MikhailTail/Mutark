import { useState } from 'react'
import { IconCheck, IconCopy } from './Icons'
import type { Lang } from '../types'

interface CodeBlockProps {
  code: string
  lang?: string
  filename?: string
  uiLang: Lang
}

export function CodeBlock({ code, lang, filename, uiLang }: CodeBlockProps) {
  const [copied, setCopied] = useState(false)

  const handleCopy = async () => {
    try {
      await navigator.clipboard.writeText(code)
      setCopied(true)
      window.setTimeout(() => setCopied(false), 1800)
    } catch {
      /* ignore */
    }
  }

  return (
    <div className="code-block">
      <div className="code-block-head">
        <span>{filename || lang || 'shell'}</span>
        <button type="button" className="code-copy-btn" onClick={handleCopy}>
          {copied ? <IconCheck size={13} /> : <IconCopy size={13} />}
          <span>{copied ? (uiLang === 'zh' ? '已复制' : 'Copied') : uiLang === 'zh' ? '复制' : 'Copy'}</span>
        </button>
      </div>
      <pre>
        <code>{code}</code>
      </pre>
    </div>
  )
}
