import { useEffect, useId, useRef, useState } from 'react'
import type { ChatItem } from '../../stores/sessionStore'
import { activityTiming, statusLabel, toolStatus } from './activityGroupModel'
import {
  commandDescription, countReadLines, diffCountsFor, extractOldNew, formatDuration,
  hasToolVerb, isCommand, parseSearchResult, toolTarget, toolVerb,
} from './toolPresentation'
import {
  IconBookmark, IconChat, IconChip, IconEditPencil, IconFileText, IconGlobe,
  IconList, IconMonitor, IconSearch, IconTerminal, IconUsers,
} from '../../components/icons'
import { DiffViewer } from './DiffViewer'
import { McpAppFrame } from './McpAppFrame'
import { openImageLightbox } from '../../components/ImageLightbox'
import './activity.css'

/** 根据工具名返回对应的细线条图标（已完成态替代 ✓/✕） */
function toolIcon(name: string) {
  switch (name) {
    case 'Bash':
    case 'PowerShell':
      return <IconTerminal size={14} />
    case 'Read':
      return <IconFileText size={14} />
    case 'Edit':
    case 'MultiEdit':
    case 'Write':
      return <IconEditPencil size={14} />
    case 'Grep':
    case 'Glob':
      return <IconSearch size={14} />
    case 'WebSearch':
    case 'WebFetch':
    case 'BrowserUse':
      return <IconGlobe size={14} />
    case 'TodoWrite':
    case 'TaskCreate':
    case 'TaskUpdate':
    case 'TaskList':
      return <IconList size={14} />
    case 'Agent':
      return <IconUsers size={14} />
    case 'SendMessage':
    case 'SessionReference':
      return <IconChat size={14} />
    case 'Memory':
      return <IconBookmark size={14} />
    case 'ComputerUse':
      return <IconMonitor size={14} />
    default:
      return <IconChip size={14} />
  }
}

/** 只刷新耗时节点，避免计时重绘 diff 和终端。 */
export function ElapsedTime({ startedAt }: { startedAt: number }) {
  const [now, setNow] = useState(Date.now)
  useEffect(() => {
    const timer = window.setInterval(() => setNow(Date.now()), 500)
    return () => window.clearInterval(timer)
  }, [])
  return <span className="activity-duration" role="timer">{formatDuration(now - startedAt)}</span>
}

export function ToolCallRow({
  item,
  live = true,
  hideMcpApp = false,
}: {
  item: ChatItem
  live?: boolean
  hideMcpApp?: boolean
}) {
  const [manual, setManual] = useState<boolean>()
  const detailsId = useId()
  const name = item.toolName ?? ''
  const input = item.input ?? {}
  const status = toolStatus(item)
  const label = statusLabel[status]
  const description = isCommand(name) && commandDescription(input)
  const target = toolTarget(name, input)
  const diff = diffCountsFor(name, input)
  const timing = activityTiming([item])
  const expanded = manual ?? (live && status === 'running' && !!item.preview)
  const statusIcon = status === 'success' ? '✓' : status === 'running' ? '◐' : status === 'queued' ? '○' : '✕'
  const showStatusMark = live || status === 'running' || status === 'queued'
  const tone = status === 'success' ? 'ok' : status

  return (
    <div className={`tool-row tool-${tone}`} data-status={tone}>
      <button
        type="button"
        className="tool-head"
        title={`${name}${target ? ' · ' + target : ''} · ${label}`}
        aria-expanded={expanded}
        aria-controls={expanded ? detailsId : undefined}
        onClick={() => setManual(!expanded)}
      >
        <span
          className={`tool-node ${showStatusMark ? `tool-node-${tone}` : `tool-node-glyph${status !== 'success' ? ' is-error' : ''}`}`}
          aria-hidden
        >
          {showStatusMark ? statusIcon : toolIcon(name)}
        </span>
        <span className="tool-label">
          {description ? <span className="tool-description">{description}</span> : (
            <>
              <span className={hasToolVerb(name) ? 'tool-verb' : 'tool-name'}>{toolVerb(name) || '工具'}</span>
              {target && <span className="tool-target">{target}</span>}
            </>
          )}
        </span>
        <span className="tool-spacer" />
        {status !== 'success' && <span className={`activity-state state-${status}`}>{label}</span>}
        {diff && (
          <span className="tool-stat">
            <span className="diff-add">+{diff.additions}</span>
            <span className="diff-del">−{diff.deletions}</span>
          </span>
        )}
        {name === 'Read' && status === 'success' && item.result && (
          <span className="tool-meta">{countReadLines(item.result.content)} 行</span>
        )}
        {live && timing.startedAt != null && <ElapsedTime startedAt={timing.startedAt} />}
        {timing.durationMs != null && <span className="tool-meta">{formatDuration(timing.durationMs)}</span>}
        <span className={`tool-chevron ${expanded ? 'open' : ''}`} aria-hidden>›</span>
      </button>
      {!hideMcpApp && item.result && name.startsWith('mcp__') && (
        <McpAppFrame toolName={name} input={input} result={item.result} />
      )}
      {expanded && <div id={detailsId} className="tool-details"><ToolDetails item={item} /></div>}
    </div>
  )
}

/** 单工具摘要直接呈现此视图，避免二次展开。 */
export function ToolDetails({ item }: { item: ChatItem }) {
  const { toolName: name = '', input = {}, result, preview } = item
  const status = toolStatus(item)
  const command = isCommand(name)
  const edit = name === 'Edit' || name === 'MultiEdit'
  const write = name === 'Write'
  const search = name === 'Grep' || name === 'Glob'
  // 命令和改动单独展示，参数区保留路径、超时、替换选项等其余输入。
  const params = { ...input }
  if (command) delete params.command
  if (write) delete params.content
  if (edit) {
    delete params.oldString
    delete params.newString
    delete params.old_string
    delete params.new_string
  }
  const failed = !!result && status !== 'success'
  return (
    <div className="activity-io">
      {Object.keys(params).length > 0 && (
        <>
          <div className="activity-caption">输入 · {name}</div>
          <pre className="tool-output">{JSON.stringify(params, null, 2)}</pre>
        </>
      )}
      {command && (
        <>
          <div className="activity-caption">命令 · {name}</div>
          <pre className="tool-output terminal">{toolTarget(name, input)}</pre>
        </>
      )}
      {(edit || write) && (
        <DiffViewer
          filePath={toolTarget(name, input)}
          {...(write ? { oldString: '', newString: String(input.content ?? '') } : extractOldNew(input))}
        />
      )}
      {result ? (
        <>
          <div className={`activity-caption state-${status}`}>
            {failed ? statusLabel[status] : '输出'}
            {name === 'Read' && !failed && ` · ${countReadLines(result.content)} 行`}
          </div>
          {!result.content ? <div className="tool-empty">无输出</div> : search && !failed ? (
            <SearchResultView content={result.content} />
          ) : (
            <pre className={`tool-output${command ? ' terminal' : ''}${failed ? ' err' : ''}`}>{result.content}</pre>
          )}
          {result.images && result.images.length > 0 && (
            <div className="tool-images">
              {result.images.map((img, i) => {
                const src = `data:${img.mediaType};base64,${img.data}`
                const label = img.name || `截图 ${i + 1}`
                return (
                  <button
                    key={`${label}-${i}`}
                    type="button"
                    className="tool-image-card"
                    title={`点击放大查看：${label}`}
                    onClick={() => openImageLightbox(src, label)}
                  >
                    <img src={src} alt={label} />
                  </button>
                )
              })}
            </div>
          )}
        </>
      ) : preview ? (
        <>
          <div className="activity-caption">实时输出</div>
          <LivePreview text={preview} />
        </>
      ) : <div className="activity-caption">{statusLabel[status]}</div>}
    </div>
  )
}

function LivePreview({ text }: { text: string }) {
  const output = useRef<HTMLPreElement>(null)
  const follow = useRef(true)
  useEffect(() => {
    const node = output.current
    if (node && follow.current) node.scrollTop = node.scrollHeight
  }, [text])
  return (
    <pre
      className="tool-output terminal"
      ref={output}
      tabIndex={0}
      onScroll={({ currentTarget: node }) => {
        follow.current = node.scrollHeight - node.scrollTop - node.clientHeight < 8
      }}
    >{text}</pre>
  )
}

function SearchResultView({ content }: { content: string }) {
  const rows = parseSearchResult(content)
  if (!rows) return <pre className="tool-output">{content}</pre>
  if (rows.length === 0) return <div className="tool-empty">无匹配</div>
  return (
    <div className="search-rows">
      {rows.map((r, i) => (
        <div key={i} className="search-row">
          <span className="search-file">{r.file}</span>
          {r.line != null && <span className="search-line">:{r.line}</span>}
          {r.code != null && r.code !== '' && <span className="search-code">{r.code}</span>}
        </div>
      ))}
    </div>
  )
}
