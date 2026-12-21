import { useRef, useState } from 'react'
import './queue.css'

export interface QueuedMessageItem {
  id: string
  text: string
  attachments?: unknown[]
  steering?: boolean
}

export type QueuedMessageAction = 'edit' | 'delete' | 'steer' | 'resume'

export interface QueuedMessageListProps {
  items: QueuedMessageItem[]
  onAction: (action: QueuedMessageAction, id: string, text?: string) => void
  paused?: boolean
}

export function QueuedMessageList({ items, onAction, paused = false }: QueuedMessageListProps) {
  const first = items[0]
  if (!first) return null

  return (
    <section className="queued-message-list" aria-label="已排队消息">
      <div className="queued-message-heading">
        <span role="status">已排队 {items.length} 条{paused && ' · 已暂停'}</span>
        {paused && (
          <button type="button" onClick={() => onAction('resume', first.id)}>恢复发送</button>
        )}
      </div>
      <ol className="queued-message-items">
        {items.map((item, index) => (
          <QueuedMessageRow key={item.id} item={item} position={index + 1} paused={paused} onAction={onAction} />
        ))}
      </ol>
    </section>
  )
}

type RowProps = Pick<QueuedMessageListProps, 'onAction' | 'paused'> & { item: QueuedMessageItem; position: number }

// 按消息 ID 挂载编辑器，前面的消息出队时草稿仍跟随原消息，消息离队时自动销毁。
function QueuedMessageRow({ item, position, paused, onAction }: RowProps) {
  const [localDraft, setDraft] = useState<string | null>(null)
  const draft = item.steering ? null : localDraft
  const editButton = useRef<HTMLButtonElement>(null)
  const count = item.attachments?.length ?? 0
  const invalid = !draft?.trim() && !count

  const closeEditor = () => {
    setDraft(null)
    editButton.current?.focus()
  }

  const save = () => {
    if (draft === null || invalid) return
    onAction('edit', item.id, draft.trim())
    closeEditor()
  }

  return (
    <li className="queued-message-item">
      <span className="queued-message-index" aria-hidden="true">{position}</span>
      <div className="queued-message-body">
        {draft === null ? (
          <span className="queued-message-text" title={item.text}>{item.text}</span>
        ) : (
          <textarea
            className="queued-message-editor"
            aria-label={`编辑第 ${position} 条排队消息`}
            aria-invalid={invalid}
            placeholder="输入消息内容"
            autoFocus
            value={draft}
            onChange={event => setDraft(event.target.value)}
            onKeyDown={event => {
              if (event.key !== 'Enter' && event.key !== 'Escape') return
              event.stopPropagation()
              if (event.nativeEvent.isComposing || event.nativeEvent.keyCode === 229) return
              if (event.key === 'Enter' && event.shiftKey) return
              event.preventDefault()
              if (event.key === 'Escape') closeEditor()
              else save()
            }}
          />
        )}
        {count > 0 && <span className="queued-message-attachments">附件 {count}</span>}
      </div>
      <div className="queued-message-actions" role="group" aria-label={`第 ${position} 条消息操作`}>
        {draft === null ? (
          <button type="button" disabled={paused || item.steering} onClick={() => onAction('steer', item.id)}
            title={paused ? '恢复发送后可引导' : '让模型优先处理这条消息'}>
            {item.steering ? '待引导' : '引导'}
          </button>
        ) : (
          <button type="button" disabled={invalid} onClick={save}>保存</button>
        )}
        <button type="button" ref={editButton} className="queued-message-quiet" disabled={item.steering}
          onClick={() => draft === null ? setDraft(item.text) : closeEditor()}>
          {draft === null ? '编辑' : '取消'}
        </button>
        {draft === null && (
          <button type="button" className="queued-message-danger" disabled={item.steering}
            onClick={() => onAction('delete', item.id)}>删除</button>
        )}
      </div>
    </li>
  )
}
