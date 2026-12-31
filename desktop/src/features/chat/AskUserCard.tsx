/**
 * AskUserCard —— AskUserQuestion 的内嵌卡片（在对话流中显示，不弹窗）
 *
 * 交互对齐 cc-haha 的 AskUserQuestion：
 *   - 多题时用页签切换，用户可先答任意一题
 *   - 每次只显示当前题，不把所有题纵向堆叠
 *   - 「下一题」只在当前题已答时可用；全部答完才可提交
 */

import { appAlert } from '../../lib/appDialog'
import {
  useEffect,
  useRef,
  useState,
  type ClipboardEvent as ReactClipboardEvent,
  type DragEvent as ReactDragEvent,
} from 'react'
import type { AskPrompt } from '../../stores/sessionStore'

/** 图片回答（data URL，后端会校验 image/* 与大小） */
export interface AskImageAttachment {
  name: string
  mimeType: string
  dataUrl: string
}

const MAX_IMAGES = 4
const MAX_IMAGE_BYTES = 5 * 1024 * 1024

export function AskUserCard({
  prompt,
  onSubmit,
  onCancel,
}: {
  prompt: AskPrompt
  onSubmit: (answers: Array<{ question: string; answer: string }>, attachments?: AskImageAttachment[]) => void
  onCancel: () => void
}) {
  const [selections, setSelections] = useState<Record<number, Set<string>>>({})
  const [custom, setCustom] = useState<Record<number, string>>({})
  const [images, setImages] = useState<AskImageAttachment[]>([])
  const [activeTab, setActiveTab] = useState(0)
  const rootRef = useRef<HTMLDivElement | null>(null)
  const fileRef = useRef<HTMLInputElement | null>(null)

  // 提问卡片出现时把它滚入可视区：卡片可能很高，落在消息区底部之外会让
  // 提交/取消按钮不可见，用户以为无法提交。
  useEffect(() => {
    const id = window.requestAnimationFrame(() => {
      rootRef.current?.scrollIntoView({ block: 'end', behavior: 'smooth' })
    })
    return () => window.cancelAnimationFrame(id)
  }, [])

  const questions = prompt.questions
  const lastIndex = questions.length - 1
  const safeTab = Math.min(Math.max(activeTab, 0), Math.max(0, lastIndex))
  const activeQ = questions[safeTab]

  const isAnswered = (qi: number): boolean =>
    (selections[qi]?.size ?? 0) > 0 || Boolean((custom[qi] ?? '').trim())

  const allAnswered = questions.every((_, i) => isAnswered(i))
  const activeAnswered = isAnswered(safeTab)

  const toggle = (qi: number, label: string, multi: boolean) => {
    setSelections(prev => {
      const cur = new Set(prev[qi] ?? [])
      if (multi) {
        cur.has(label) ? cur.delete(label) : cur.add(label)
      } else {
        if (cur.has(label) && cur.size === 1) cur.clear()
        else {
          cur.clear()
          cur.add(label)
        }
      }
      return { ...prev, [qi]: cur }
    })
    // 选项与自定义回答互斥（与 cc-haha 一致）
    setCustom(prev => {
      if (!prev[qi]) return prev
      const next = { ...prev }
      delete next[qi]
      return next
    })
  }

  const changeCustom = (qi: number, value: string) => {
    setCustom(prev => {
      const next = { ...prev }
      if (value) next[qi] = value
      else delete next[qi]
      return next
    })
    if (value.trim()) {
      setSelections(prev => {
        if (!prev[qi]) return prev
        const next = { ...prev }
        delete next[qi]
        return next
      })
    }
  }

  /** 添加图片（文件选择 / 粘贴 / 拖入）：仅 image/*，单张 ≤5MB，最多 4 张 */
  const addFiles = (fileList: FileList | File[] | null) => {
    if (!fileList) return
    const incoming = Array.from(fileList).filter(f => f.type.startsWith('image/'))
    if (incoming.length === 0) {
      appAlert('只能上传图片文件')
      return
    }
    const room = MAX_IMAGES - images.length
    if (room <= 0) {
      appAlert(`最多上传 ${MAX_IMAGES} 张图片`)
      return
    }
    const accepted = incoming.slice(0, room).filter(f => {
      if (f.size > MAX_IMAGE_BYTES) {
        appAlert(`图片「${f.name}」超过 5MB，已跳过`)
        return false
      }
      return true
    })
    if (accepted.length === 0) return
    void Promise.all(
      accepted.map(
        f =>
          new Promise<AskImageAttachment | null>(resolve => {
            const reader = new FileReader()
            reader.onload = () =>
              resolve({ name: f.name, mimeType: f.type || 'image/png', dataUrl: String(reader.result ?? '') })
            reader.onerror = () => resolve(null)
            reader.readAsDataURL(f)
          }),
      ),
    ).then(list => {
      const ok = list.filter((x): x is AskImageAttachment => x !== null && x.dataUrl.startsWith('data:image/'))
      if (ok.length > 0) setImages(prev => [...prev, ...ok].slice(0, MAX_IMAGES))
    })
  }

  const handlePaste = (e: ReactClipboardEvent) => {
    const files = Array.from(e.clipboardData.files).filter(f => f.type.startsWith('image/'))
    if (files.length > 0) {
      e.preventDefault()
      addFiles(files)
    }
  }
  const handleDrop = (e: ReactDragEvent) => {
    if (e.dataTransfer.files.length > 0) {
      e.preventDefault()
      addFiles(e.dataTransfer.files)
    }
  }

  const submit = () => {
    if (!allAnswered) return
    const answers = questions.map((q, qi) => {
      const customText = (custom[qi] ?? '').trim()
      const picked = [...(selections[qi] ?? [])]
      return { question: q.question, answer: customText || picked.join('；') || '（未选择）' }
    })
    onSubmit(answers, images.length > 0 ? images : undefined)
  }

  return (
    <div
      className="ask-inline"
      ref={rootRef}
      onPaste={handlePaste}
      onDragOver={e => e.preventDefault()}
      onDrop={handleDrop}
    >
      <div className="ask-inline-head">
        <span>❓ Mutark 需要你的输入</span>
        {questions.length > 1 && (
          <span className="ask-inline-count">
            {safeTab + 1} / {questions.length}
          </span>
        )}
      </div>

      {/* 多题：页签（可自由选择先答哪题；✓ 表示已答） */}
      {questions.length > 1 && (
        <div className="ask-tabs" role="tablist">
          {questions.map((q, i) => (
            <button
              key={i}
              type="button"
              role="tab"
              aria-selected={i === safeTab}
              className={`ask-tab ${i === safeTab ? 'active' : ''}`}
              onClick={() => setActiveTab(i)}
              title={q.question}
            >
              {isAnswered(i) && <span className="ask-tab-check">✓</span>}
              {q.header || `Q${i + 1}`}
            </button>
          ))}
        </div>
      )}

      <div className="ask-inline-body">
        {activeQ && (
          <div className="ask-inline-q">
            <div className="ask-inline-title">
              {/* 单题时没有页签，保留 header 上下文；多题时 header 已在页签里 */}
              {questions.length === 1 && activeQ.header && (
                <span className="ask-q-badge">{activeQ.header}</span>
              )}
              {activeQ.question}
              {activeQ.multiSelect && <span className="ask-multi-hint">可多选</span>}
            </div>
            {activeQ.options && activeQ.options.length > 0 && (
              <div className="ask-options">
                {activeQ.options.map(opt => {
                  const sel = selections[safeTab] ?? new Set<string>()
                  return (
                    <button
                      key={opt.label}
                      className={`ask-option ${sel.has(opt.label) ? 'sel' : ''}`}
                      onClick={() => toggle(safeTab, opt.label, !!activeQ.multiSelect)}
                      title={opt.description}
                    >
                      <span className="ask-check">
                        {sel.has(opt.label) ? (activeQ.multiSelect ? '☑' : '◉') : activeQ.multiSelect ? '☐' : '○'}
                      </span>
                      <span className="ask-opt-main">
                        <span className="ask-opt-label">{opt.label}</span>
                        {opt.description && <span className="ask-opt-desc">{opt.description}</span>}
                      </span>
                    </button>
                  )
                })}
              </div>
            )}
            <label className="ask-custom-label">其他（自定义回答）</label>
            <textarea
              className="ask-custom"
              rows={2}
              placeholder="也可以直接输入你的回答…（Ctrl/⌘+Enter 提交）"
              value={custom[safeTab] ?? ''}
              onChange={e => changeCustom(safeTab, e.target.value)}
              onKeyDown={e => {
                if (e.key === 'Enter' && (e.ctrlKey || e.metaKey) && allAnswered) {
                  e.preventDefault()
                  submit()
                }
              }}
            />

            {/* 回答附图：点击选择 / 粘贴 / 拖入；随回答一起发给模型 */}
            <div className="ask-attach-row">
              <button type="button" className="ask-attach-btn" onClick={() => fileRef.current?.click()}>
                ＋ 上传图片
              </button>
              <span className="ask-attach-hint">
                {images.length}/{MAX_IMAGES} · 支持粘贴或拖入
              </span>
              <input
                ref={fileRef}
                type="file"
                accept="image/*"
                multiple
                className="ask-attach-input"
                onChange={e => {
                  addFiles(e.target.files)
                  e.target.value = ''
                }}
              />
            </div>
            {images.length > 0 && (
              <div className="ask-thumbs">
                {images.map((img, i) => (
                  <div key={`${img.name}-${i}`} className="ask-thumb" title={img.name}>
                    <img src={img.dataUrl} alt={img.name} />
                    <button
                      type="button"
                      className="ask-thumb-del"
                      title="移除图片"
                      onClick={() => setImages(prev => prev.filter((_, idx) => idx !== i))}
                    >
                      ×
                    </button>
                  </div>
                ))}
              </div>
            )}
          </div>
        )}
      </div>

      <div className="ask-inline-foot">
        <button className="ask-btn" onClick={onCancel}>取消</button>
        <div className="ask-foot-actions">
          {questions.length > 1 && safeTab < lastIndex && (
            <button
              className="ask-btn"
              disabled={!activeAnswered}
              onClick={() => setActiveTab(safeTab + 1)}
              title={activeAnswered ? '回答下一题' : '先回答当前题'}
            >
              下一题 →
            </button>
          )}
          <button
            className="ask-btn primary"
            disabled={!allAnswered}
            onClick={submit}
            title={allAnswered ? '提交全部回答' : '还有题目未回答'}
          >
            提交
          </button>
        </div>
      </div>
    </div>
  )
}
