/**
 * WelcomeScreen —— 无任何会话时的欢迎空状态（对齐 cc-haha）
 *
 * 居中插画/标题 + 输入框（含附件 / 权限 / 模型工具栏，提交即新建会话）+ 快捷建议 + 最近会话。
 */

import { useEffect, useMemo, useRef, useState } from 'react'
import { searchWorkspaceFiles, type ProviderInput, type SessionRow, type WorkspaceFileHit } from '../../api/client'
import { RichSelect, type RichOption } from './RichSelect'
import { SlashMenu } from './SlashMenu'
import { MentionMenu } from './MentionMenu'
import {
  buildMentionEntries,
  buildSlashEntries,
  detectMentionTrigger,
  detectSlashTrigger,
  replaceTriggerSpan,
  type MentionEntry,
  type SlashEntry,
  type TriggerSpan,
} from './composerCommands'
import { ComposerPlusMenu } from './ComposerPlusMenu'
import { useComposerDictation } from '../voiceInput/useComposerDictation'
import { VoiceInputButton } from '../voiceInput/VoiceInputButton'
import { VoiceRecordingBar } from '../voiceInput/VoiceRecordingBar'
import { PromptOptimizeButton } from './PromptOptimizeButton'
import { WelcomeSeasonalAccent } from './WelcomeSeasonalAccent'
import { useSkillStore } from '../../stores/skillStore'
import {
  IconShield,
  IconBolt,
  IconPlay,
  IconBan,
  IconPick,
  IconArrowUp,
  IconSearch,
  IconTerminal,
  IconFileDiff,
  IconEditPencil,
  IconChat,
  IconFolder,
  IconChevron,
  FileIcon,
} from '../../components/icons'
import { ModelIcon } from '../../components/BrandIcon'

/** 权限模式选项（与主对话工具栏一致） */
const PERMISSION_OPTIONS: RichOption[] = [
  { value: 'default', icon: <IconShield />, label: '询问权限', description: '写文件 / 执行命令前先确认' },
  { value: 'acceptEdits', icon: <IconBolt />, label: '自动接受编辑', description: '写文件无需询问，命令仍需确认' },
  { value: 'plan', icon: <IconPlay />, label: '计划模式', description: '只读探索，所有改动需审批', badge: '只读', badgeTone: 'warn' },
  { value: 'dontAsk', icon: <IconBan />, label: '拒绝未批准', description: '拒绝所有未预批准的写 / 执行操作' },
  { value: 'bypassPermissions', icon: <IconPick />, label: '跳过权限', description: '对 Shell 和文件系统的完整访问', danger: true, badge: '高风险', badgeTone: 'danger' },
]
const PERMISSION_LABEL: Record<string, string> = {
  default: '询问权限',
  acceptEdits: '自动接受编辑',
  plan: '计划模式',
  dontAsk: '拒绝未批准',
  bypassPermissions: '跳过权限',
}

interface Attachment {
  name: string
  mimeType: string
  dataUrl: string
}

const SUGGESTIONS = [
  { id: 'repo', icon: <IconSearch size={14} />, title: '解释仓库结构', text: '解释这个仓库的结构' },
  { id: 'test', icon: <IconTerminal size={14} />, title: '修复失败测试', text: '修复失败的测试' },
  { id: 'diff', icon: <IconFileDiff size={14} />, title: '审查未提交改动', text: '审查未提交的改动' },
  { id: 'feat', icon: <IconEditPencil size={14} />, title: '编写新功能', text: '写一个新功能' },
]

function folderLabel(cwd?: string): string {
  if (!cwd) return ''
  const parts = cwd.replace(/\\/g, '/').replace(/\/+$/, '').split('/').filter(Boolean)
  return parts[parts.length - 1] || cwd
}

function relTime(ts?: number): string {
  if (!ts) return ''
  const m = Math.floor((Date.now() - ts) / 60000)
  if (m < 1) return '刚刚'
  if (m < 60) return `${m}分钟前`
  const h = Math.floor(m / 60)
  if (h < 24) return `${h}小时前`
  const d = Math.floor(h / 24)
  return `${d}天前`
}

export function WelcomeScreen({
  recentSessions,
  onOpenSession,
  onNewChat,
  modelChoices,
  activeModel,
  onChangeModel,
  permissionMode,
  onChangePermissionMode,
  reasoning,
  onChangeReasoning,
  baseUrl,
  cwd,
  provider,
  onOpenVoiceSettings,
}: {
  recentSessions: SessionRow[]
  onOpenSession: (id: string) => void
  onNewChat: (payload: { text: string; attachments?: Attachment[] }) => void
  modelChoices: Array<{ model: string; provider: string }>
  activeModel: string
  onChangeModel: (model: string) => void
  permissionMode: string
  onChangePermissionMode: (mode: string) => void
  reasoning: number | null
  onChangeReasoning: (level: number | null) => void
  /** runtime 基址与工作目录：欢迎页 "/" 面板加载技能用 */
  baseUrl?: string
  cwd?: string
  provider?: ProviderInput
  onOpenVoiceSettings?: () => void
}) {
  const [text, setText] = useState('')
  const [files, setFiles] = useState<Attachment[]>([])
  const fileRef = useRef<HTMLInputElement | null>(null)
  const textareaRef = useRef<HTMLTextAreaElement | null>(null)
  // 自动调整欢迎页输入框高度（随内容拉高至 220px 后滚动）
  useEffect(() => {
    const el = textareaRef.current
    if (!el) return
    el.style.height = 'auto'
    const maxH = 220
    const nextH = Math.min(maxH, Math.max(66, el.scrollHeight))
    el.style.height = `${nextH}px`
    el.style.overflowY = el.scrollHeight > maxH ? 'auto' : 'hidden'
  }, [text])
  /** 斜杠命令面板与 "@" 引用面板（与主输入栏完全一致） */
  const [slashQuery, setSlashQuery] = useState<string | null>(null)
  const [slashIdx, setSlashIdx] = useState(0)
  const [mentionSpan, setMentionSpan] = useState<TriggerSpan | null>(null)
  const [mentionIdx, setMentionIdx] = useState(0)
  const [mentionFiles, setMentionFiles] = useState<WorkspaceFileHit[]>([])
  const [mentionLoadingFiles, setMentionLoadingFiles] = useState(false)
  /** 已选工作流技能 chip */
  const [activeSkill, setActiveSkill] = useState<string | null>(null)
  const slashSkills = useSkillStore(s => s.skills)
  const skillLoading = useSkillStore(s => s.loading)
  const skillError = useSkillStore(s => s.error)
  const slashEntries = useMemo(
    () => (slashQuery === null ? [] : buildSlashEntries(slashQuery, slashSkills, { inActiveChat: false })),
    [slashQuery, slashSkills],
  )
  const mentionEntries = useMemo(
    () =>
      mentionSpan
        ? buildMentionEntries({
            query: mentionSpan.query,
            skills: slashSkills,
            files: mentionFiles,
          })
        : [],
    [mentionSpan, slashSkills, mentionFiles],
  )

  // 挂载即预加载技能：避免 baseUrl 尚未就绪时输入导致首次加载被跳过
  useEffect(() => {
    if (baseUrl) void useSkillStore.getState().load(baseUrl, cwd ?? '')
  }, [baseUrl, cwd])

  useEffect(() => {
    if (!mentionSpan || !baseUrl || !cwd) {
      setMentionLoadingFiles(false)
      return
    }
    let cancelled = false
    setMentionLoadingFiles(true)
    const timer = window.setTimeout(() => {
      void searchWorkspaceFiles(baseUrl, { cwd, q: mentionSpan.query, limit: 12 })
        .then(hits => {
          if (!cancelled) setMentionFiles(hits)
        })
        .catch(() => {
          if (!cancelled) setMentionFiles([])
        })
        .finally(() => {
          if (!cancelled) setMentionLoadingFiles(false)
        })
    }, 80)
    return () => {
      cancelled = true
      window.clearTimeout(timer)
    }
  }, [mentionSpan?.query, Boolean(mentionSpan), baseUrl, cwd])

  /** 输入变化：行首 "/" 弹斜杠命令（含 /swarm /plan）；任意位置 "@" 弹引用面板 */
  const onTextChange = (value: string, caretOverride?: number) => {
    setText(value)
    const caret = caretOverride ?? textareaRef.current?.selectionStart ?? value.length
    const slash = detectSlashTrigger(value, caret)
    if (slash) {
      setSlashQuery(slash.query)
      setSlashIdx(0)
      setMentionSpan(null)
      const sk = useSkillStore.getState()
      if (baseUrl) {
        if (!sk.loaded) void sk.load(baseUrl, cwd ?? '')
        else if (sk.skills.length === 0) void sk.reload()
      }
      return
    }
    setSlashQuery(null)

    const mention = detectMentionTrigger(value, caret)
    if (mention) {
      setMentionSpan(mention)
      setMentionIdx(0)
      const sk = useSkillStore.getState()
      if (baseUrl && !sk.loaded) void sk.load(baseUrl, cwd ?? '')
    } else {
      setMentionSpan(null)
    }
  }

  const pickSlashEntry = (entry: SlashEntry) => {
    setSlashQuery(null)
    if (entry.behavior === 'prefix') {
      const prefix = `/${entry.name} `
      setActiveSkill(null)
      setText(prefix)
      requestAnimationFrame(() => {
        const el = textareaRef.current
        if (el) {
          el.focus()
          el.setSelectionRange(prefix.length, prefix.length)
        }
      })
      return
    }
    setActiveSkill(entry.name)
    setText('')
    requestAnimationFrame(() => textareaRef.current?.focus())
  }

  const pickMentionEntry = (entry: MentionEntry) => {
    if (!mentionSpan) return
    const { value, caret } = replaceTriggerSpan(text, mentionSpan, entry.insertText)
    setText(value)
    setMentionSpan(null)
    requestAnimationFrame(() => {
      const el = textareaRef.current
      if (el) {
        el.focus()
        el.setSelectionRange(caret, caret)
      }
    })
  }

  /** 选中技能：以 @技能 chip 嵌入输入框（与主输入栏一致），不自动发送 */
  const pickSkill = (name: string) => {
    setActiveSkill(name)
    setSlashQuery(null)
    setMentionSpan(null)
    requestAnimationFrame(() => textareaRef.current?.focus())
  }

  const submit = () => {
    const raw = text.trim()
    if (!raw && files.length === 0 && !activeSkill) return
    // 有技能 chip 时前置 /技能名，后端解析展开正文；气泡仍只显示 /名称 参数
    const t = activeSkill ? (raw ? `/${activeSkill} ${raw}` : `/${activeSkill}`) : raw
    onNewChat({ text: t, ...(files.length > 0 ? { attachments: files } : {}) })
    setActiveSkill(null)
    setText('')
    setFiles([])
  }

  /** 欢迎页语音输入（对齐 cc-haha） */
  const dictation = useComposerDictation({
    baseUrl,
    textareaRef,
    value: text,
    onChange: v => onTextChange(v),
    onSubmit: submit,
  })

  /** 读取文件为 data URL 附件 */
  const addFiles = (list: FileList | File[] | null) => {
    if (!list) return
    const MAX_FILES = 8
    const accepted = Array.from(list).slice(0, MAX_FILES - files.length)
    void Promise.all(
      accepted.map(
        f =>
          new Promise<Attachment | null>(resolve => {
            const reader = new FileReader()
            reader.onload = () =>
              resolve({ name: f.name, mimeType: f.type || 'application/octet-stream', dataUrl: String(reader.result ?? '') })
            reader.onerror = () => resolve(null)
            reader.readAsDataURL(f)
          }),
      ),
    ).then(loaded => {
      const ok = loaded.filter((x): x is Attachment => !!x && x.dataUrl.startsWith('data:'))
      if (ok.length > 0) setFiles(prev => [...prev, ...ok].slice(0, MAX_FILES))
    })
  }

  const modelOptions = modelChoices.map(c => c.model)
  const modelOpts: RichOption[] = (modelOptions.includes(activeModel) ? modelOptions : [activeModel, ...modelOptions])
    .filter(Boolean)
    .map(m => {
      const provider = modelChoices.find(c => c.model === m)?.provider
      // 按供应商分组（与主输入栏一致）
      return { value: m, label: m, group: provider, icon: <ModelIcon model={m} providerName={provider} size={16} /> }
    })

  const workspaceName = folderLabel(cwd)

  return (
    <div className="welcome">
      <div className="welcome-ambient" aria-hidden="true" />
      <div className="welcome-inner">
        <div className="welcome-hero">
          <div className="welcome-emblem-wrap">
            <div className="welcome-emblem-glow" aria-hidden="true" />
            <div className="welcome-emblem">
              <img className="welcome-mascot" src="./welcome-mascot.png" alt="Mutark" />
            </div>
          </div>
          <h1 className="welcome-title">今天想做点什么？</h1>
          <p className="welcome-sub">Mutark 可以读取项目、编写代码、操控工具并运行命令。</p>
          {workspaceName && (
            <div className="welcome-workspace-pill" title={cwd}>
              <IconFolder size={13} />
              <span>{workspaceName}</span>
            </div>
          )}
        </div>

        <div
          className="welcome-composer"
          onDragOver={e => {
            if (Array.from(e.dataTransfer.items).some(i => i.kind === 'file')) e.preventDefault()
          }}
          onDrop={e => {
            if (e.dataTransfer.files.length > 0) {
              e.preventDefault()
              addFiles(e.dataTransfer.files)
            }
          }}
        >
          {/* 季节天气 UI 彩蛋（含右上角可关闭小 tab 条） */}
          <WelcomeSeasonalAccent />
          {/* 技能 chip：选中的斜杠技能以 @技能 嵌入，便于与普通输入区分 */}
          {activeSkill && (
            <div className="composer-skills">
              <span className="composer-skill-chip" title={`引用技能 /${activeSkill}`}>
                <span className="csc-at">@</span>
                <span className="csc-name">{activeSkill}</span>
                <button type="button" className="csc-del" title="移除技能" onClick={() => setActiveSkill(null)}>
                  ×
                </button>
              </span>
            </div>
          )}
          {files.length > 0 && (
            <div className="composer-files">
              {files.map((f, i) => {
                const isImg = f.mimeType.startsWith('image/') || f.dataUrl.startsWith('data:image/')
                if (isImg) {
                  return (
                    <div key={`${f.name}-${i}`} className="composer-img-chip" title={f.name}>
                      <img src={f.dataUrl} alt={f.name} />
                      <button
                        type="button"
                        className="cic-del"
                        title="移除图片"
                        aria-label="移除图片"
                        onClick={() => setFiles(prev => prev.filter((_, idx) => idx !== i))}
                      >
                        ×
                      </button>
                    </div>
                  )
                }
                const dot = f.name.lastIndexOf('.')
                const ext = dot >= 0 ? f.name.slice(dot + 1).toLowerCase() : ''
                return (
                  <div key={`${f.name}-${i}`} className="composer-file-chip" title={f.name}>
                    <span className="cfc-ico">
                      <FileIcon ext={ext} size={14} />
                    </span>
                    <span className="cfc-name">{f.name}</span>
                    <button
                      type="button"
                      className="cfc-del"
                      title="移除"
                      aria-label="移除"
                      onClick={() => setFiles(prev => prev.filter((_, idx) => idx !== i))}
                    >
                      ×
                    </button>
                  </div>
                )
              })}
            </div>
          )}
          <textarea
            ref={textareaRef}
            className="welcome-input"
            placeholder="随便问点什么…（输入 / 执行命令如 /swarm，输入 @ 引用文件或技能）"
            value={text}
            onChange={e => onTextChange(e.target.value, e.target.selectionStart ?? e.target.value.length)}
            onPaste={e => {
              const pasted = Array.from(e.clipboardData.files)
              if (pasted.length > 0) {
                e.preventDefault()
                addFiles(pasted)
              }
            }}
            onBlur={() => {
              setSlashQuery(null)
              setMentionSpan(null)
            }}
            onKeyDown={e => {
              if (e.nativeEvent.isComposing || e.keyCode === 229) return
              // "/" 斜杠面板优先处理键盘
              if (slashQuery !== null && slashEntries.length > 0) {
                if (e.key === 'ArrowDown') {
                  e.preventDefault()
                  setSlashIdx(i => (i + 1) % slashEntries.length)
                  return
                }
                if (e.key === 'ArrowUp') {
                  e.preventDefault()
                  setSlashIdx(i => (i - 1 + slashEntries.length) % slashEntries.length)
                  return
                }
                if (e.key === 'Enter' || e.key === 'Tab') {
                  e.preventDefault()
                  pickSlashEntry(slashEntries[slashIdx] ?? slashEntries[0]!)
                  return
                }
                if (e.key === 'Escape') {
                  e.preventDefault()
                  setSlashQuery(null)
                  return
                }
              }
              // "@" 引用面板优先处理键盘
              if (mentionSpan !== null && mentionEntries.length > 0) {
                if (e.key === 'ArrowDown') {
                  e.preventDefault()
                  setMentionIdx(i => (i + 1) % mentionEntries.length)
                  return
                }
                if (e.key === 'ArrowUp') {
                  e.preventDefault()
                  setMentionIdx(i => (i - 1 + mentionEntries.length) % mentionEntries.length)
                  return
                }
                if (e.key === 'Enter' || e.key === 'Tab') {
                  e.preventDefault()
                  pickMentionEntry(mentionEntries[mentionIdx] ?? mentionEntries[0]!)
                  return
                }
                if (e.key === 'Escape') {
                  e.preventDefault()
                  setMentionSpan(null)
                  return
                }
              }
              if (e.key === 'Enter' && !e.shiftKey) {
                e.preventDefault()
                submit()
              }
            }}
            rows={3}
          />
          {slashQuery !== null && (
            <SlashMenu
              entries={slashEntries}
              activeIndex={slashIdx}
              onPick={pickSlashEntry}
              loading={skillLoading}
              error={skillError}
              query={slashQuery}
            />
          )}
          {mentionSpan !== null && (
            <MentionMenu
              entries={mentionEntries}
              activeIndex={mentionIdx}
              onPick={pickMentionEntry}
              loadingFiles={mentionLoadingFiles}
              query={mentionSpan.query}
            />
          )}
          <div className="welcome-composer-foot" style={dictation.phase !== 'idle' ? { display: 'none' } : undefined}>
            <ComposerPlusMenu
              baseUrl={baseUrl}
              cwd={cwd}
              onAddFiles={() => fileRef.current?.click()}
              onPickSkill={name => pickSkill(name)}
              onTriggerSlash={() => {
                onTextChange('/')
                requestAnimationFrame(() => {
                  const el = textareaRef.current
                  if (!el) return
                  el.focus()
                  el.setSelectionRange(1, 1)
                })
              }}
            />
            <input
              ref={fileRef}
              type="file"
              multiple
              className="composer-file-input"
              onChange={e => {
                addFiles(e.target.files)
                e.target.value = ''
              }}
            />
            <div className="composer-spacer" />
            <div className="composer-chips">
              <RichSelect
                direction="down"
                value={permissionMode}
                options={PERMISSION_OPTIONS}
                onChange={onChangePermissionMode}
                triggerIcon={
                  <span
                    className={`composer-perm-dot ${
                      permissionMode === 'bypassPermissions'
                        ? 'danger'
                        : permissionMode === 'plan'
                          ? 'warn'
                          : permissionMode === 'acceptEdits'
                            ? 'accent'
                            : permissionMode === 'dontAsk'
                              ? 'muted'
                              : 'ok'
                    }`}
                  />
                }
                triggerLabel={PERMISSION_LABEL[permissionMode] ?? '权限'}
                title="执行权限策略"
              />
              <RichSelect
                direction="down"
                variant="ghost"
                value={activeModel}
                options={modelOpts}
                onChange={onChangeModel}
                triggerIcon={
                  <ModelIcon
                    model={activeModel}
                    providerName={modelChoices.find(c => c.model === activeModel)?.provider}
                    size={15}
                  />
                }
                triggerLabel={activeModel}
                title="选择模型"
              />
              <span className="composer-divider" aria-hidden="true" />
              <RichSelect
                direction="down"
                variant="ghost"
                value={reasoning == null ? 'off' : String(reasoning)}
                options={[
                  { value: 'off', label: '默认' },
                  { value: '0', label: '低' },
                  { value: '1', label: '中' },
                  { value: '2', label: '高' },
                  { value: '3', label: '极高' },
                  { value: '4', label: '最大' },
                ]}
                onChange={v => onChangeReasoning(v === 'off' ? null : Number(v))}
                triggerLabel={reasoning == null ? '默认' : ['低', '中', '高', '极高', '最大'][reasoning] ?? '默认'}
                title="推理强度（仅对支持思考/推理的模型生效）"
              />
            </div>
            <PromptOptimizeButton
              baseUrl={baseUrl}
              sessionId={null}
              workDir={cwd}
              value={text}
              onChange={v => onTextChange(v)}
              provider={provider}
              model={activeModel}
            />
            <VoiceInputButton
              dictation={dictation}
              baseUrl={baseUrl}
              onOpenVoiceSettings={onOpenVoiceSettings}
            />
            <button
              className="composer-send send"
              onClick={submit}
              disabled={!text.trim() && files.length === 0 && !activeSkill}
              title="开始新对话"
              aria-label="发送"
            >
              <IconArrowUp size={16} />
            </button>
          </div>
          {dictation.phase !== 'idle' && <VoiceRecordingBar dictation={dictation} />}
        </div>

        <div className="welcome-suggestions">
          {SUGGESTIONS.map(s => (
            <button key={s.id} className="welcome-chip" onClick={() => onNewChat({ text: s.text })}>
              <span className="welcome-chip-icon">{s.icon}</span>
              <span className="welcome-chip-text">{s.title}</span>
            </button>
          ))}
        </div>

        {recentSessions.length > 0 && (
          <div className="welcome-recent">
            <div className="welcome-recent-head">
              <span className="welcome-recent-title">最近会话</span>
              <span className="welcome-recent-count">{recentSessions.length}</span>
            </div>
            <div className="welcome-recent-card">
              {recentSessions.map(s => (
                <button key={s.id} className="welcome-recent-row" onClick={() => onOpenSession(s.id)} title={s.title || s.id}>
                  <span className="welcome-recent-icon">
                    <IconChat size={14} />
                  </span>
                  <span className="welcome-recent-name">{s.title || '新对话'}</span>
                  <span className="welcome-recent-meta">
                    <span className="welcome-recent-time">{relTime(s.updatedAt)}</span>
                    <span className="welcome-recent-arrow" aria-hidden="true">
                      <IconChevron size={13} />
                    </span>
                  </span>
                </button>
              ))}
            </div>
          </div>
        )}
      </div>
    </div>
  )
}
