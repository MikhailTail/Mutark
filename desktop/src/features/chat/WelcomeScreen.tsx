/**
 * WelcomeScreen —— 无任何会话时的欢迎空状态（对齐 cc-haha）
 *
 * 居中插画/标题 + 输入框（含附件 / 权限 / 模型工具栏，提交即新建会话）+ 快捷建议 + 最近会话。
 */

import { useEffect, useMemo, useRef, useState } from 'react'
import type { SessionRow } from '../../api/client'
import { RichSelect, type RichOption } from './RichSelect'
import { SlashMenu } from './SlashMenu'
import { useSkillStore } from '../../stores/skillStore'
import { IconShield, IconBolt, IconPlay, IconBan, IconPick, IconSend } from '../../components/icons'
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
  { icon: '🔍', text: '解释这个仓库的结构' },
  { icon: '✕', text: '修复失败的测试' },
  { icon: '◉', text: '审查未提交的改动' },
  { icon: '✎', text: '写一个新功能' },
]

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
}) {
  const [text, setText] = useState('')
  const [files, setFiles] = useState<Attachment[]>([])
  const fileRef = useRef<HTMLInputElement | null>(null)
  const textareaRef = useRef<HTMLTextAreaElement | null>(null)
  /** 斜杠命令面板状态（与主输入栏一致） */
  const [slashQuery, setSlashQuery] = useState<string | null>(null)
  const [slashIdx, setSlashIdx] = useState(0)
  /** 已选技能：以 @技能 chip 嵌入输入框（与主输入栏一致） */
  const [activeSkill, setActiveSkill] = useState<string | null>(null)
  const slashSkills = useSkillStore(s => s.skills)
  const slashCandidates = useMemo(() => {
    if (slashQuery === null) return []
    const q = slashQuery.toLowerCase()
    return slashSkills
      .filter(
        s =>
          s.enabled &&
          s.userInvocable &&
          (s.name.toLowerCase().startsWith(q) || (s.name.includes(':') && s.name.toLowerCase().split(':')[1]!.startsWith(q))),
      )
      .slice(0, 8)
  }, [slashQuery, slashSkills])

  // 挂载即预加载技能：避免 baseUrl 尚未就绪时输入导致首次加载被跳过
  useEffect(() => {
    if (baseUrl) void useSkillStore.getState().load(baseUrl, cwd ?? '')
  }, [baseUrl, cwd])

  /** 输入变化：以 / 开头且无空格 → 打开斜杠面板（技能未加载/列表为空时重试加载） */
  const onTextChange = (value: string) => {
    setText(value)
    const m = /^\/([^\s]*)$/.exec(value)
    if (m) {
      setSlashQuery(m[1] ?? '')
      setSlashIdx(0)
      const sk = useSkillStore.getState()
      if (baseUrl) {
        if (!sk.loaded) void sk.load(baseUrl, cwd ?? '')
        else if (sk.skills.length === 0) void sk.reload()
      }
    } else {
      setSlashQuery(null)
    }
  }

  /** 选中技能：以 @技能 chip 嵌入输入框（与主输入栏一致），不自动发送 */
  const pickSkill = (name: string) => {
    setActiveSkill(name)
    setText('')
    setSlashQuery(null)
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

  /** 读取文件为 data URL 附件 */
  const addFiles = (list: FileList | File[] | null) => {
    if (!list) return
    const MAX_FILES = 8
    const MAX_BYTES = 20 * 1024 * 1024
    const accepted = Array.from(list)
      .slice(0, MAX_FILES - files.length)
      .filter(f => f.size <= MAX_BYTES)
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

  return (
    <div className="welcome">
      <div className="welcome-inner">
        <div className="welcome-hero">
          <img className="welcome-mascot" src="./welcome-mascot.png" alt="Mutark" />
          <h1 className="welcome-title">今天想做点什么？</h1>
          <p className="welcome-sub">Mutark 可以读取项目、修改代码并运行命令。</p>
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
              {files.map((f, i) => (
                <span key={`${f.name}-${i}`} className="composer-file-chip" title={f.name}>
                  <span className="cfc-name">
                    {f.mimeType.startsWith('image/') ? '🖼' : f.mimeType === 'application/pdf' ? '📄' : '📎'} {f.name}
                  </span>
                  <button type="button" className="cfc-del" title="移除" onClick={() => setFiles(prev => prev.filter((_, idx) => idx !== i))}>
                    ×
                  </button>
                </span>
              ))}
            </div>
          )}
          <textarea
            ref={textareaRef}
            className="welcome-input"
            placeholder="随便问点什么…（输入 / 选择技能）"
            value={text}
            onChange={e => onTextChange(e.target.value)}
            onPaste={e => {
              const pasted = Array.from(e.clipboardData.files)
              if (pasted.length > 0) {
                e.preventDefault()
                addFiles(pasted)
              }
            }}
            onBlur={() => setSlashQuery(null)}
            onKeyDown={e => {
              // 斜杠面板打开时优先处理键盘（与主输入栏一致）
              if (slashQuery !== null && slashCandidates.length > 0) {
                if (e.key === 'ArrowDown') {
                  e.preventDefault()
                  setSlashIdx(i => (i + 1) % slashCandidates.length)
                  return
                }
                if (e.key === 'ArrowUp') {
                  e.preventDefault()
                  setSlashIdx(i => (i - 1 + slashCandidates.length) % slashCandidates.length)
                  return
                }
                if (e.key === 'Enter' || e.key === 'Tab') {
                  e.preventDefault()
                  pickSkill(slashCandidates[slashIdx]?.name ?? slashCandidates[0]!.name)
                  return
                }
                if (e.key === 'Escape') {
                  e.preventDefault()
                  setSlashQuery(null)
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
          {slashQuery !== null && slashCandidates.length > 0 && (
            <SlashMenu candidates={slashCandidates} activeIndex={slashIdx} onPick={s => pickSkill(s.name)} />
          )}
          <div className="welcome-composer-foot">
            <div className="welcome-tools">
              <button type="button" className="composer-icon-btn" title="添加文件" onClick={() => fileRef.current?.click()}>
                +
              </button>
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
              <RichSelect
                direction="down"
                value={permissionMode}
                options={PERMISSION_OPTIONS}
                onChange={onChangePermissionMode}
                triggerIcon={PERMISSION_OPTIONS.find(o => o.value === permissionMode)?.icon}
                triggerLabel={PERMISSION_LABEL[permissionMode] ?? '权限'}
                title="执行权限策略"
              />
              <RichSelect
                direction="down"
                value={activeModel}
                options={modelOpts}
                onChange={onChangeModel}
                triggerIcon={
                  <ModelIcon
                    model={activeModel}
                    providerName={modelChoices.find(c => c.model === activeModel)?.provider}
                    size={16}
                  />
                }
                triggerLabel={activeModel}
                title="选择模型"
              />
              <RichSelect
                direction="down"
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
                triggerIcon={<IconBolt />}
                triggerLabel={reasoning == null ? '推理' : ['低', '中', '高', '极高', '最大'][reasoning] ?? '推理'}
                title="推理强度（仅对支持思考/推理的模型生效）"
              />
            </div>
            <button
              className="welcome-send"
              onClick={submit}
              disabled={!text.trim() && files.length === 0 && !activeSkill}
              title="开始新对话"
            >
              <IconSend size={20} />
            </button>
          </div>
        </div>

        <div className="welcome-suggestions">
          {SUGGESTIONS.map(s => (
            <button key={s.text} className="welcome-chip" onClick={() => onNewChat({ text: s.text })}>
              <span className="welcome-chip-icon">{s.icon}</span>
              {s.text}
            </button>
          ))}
        </div>

        {recentSessions.length > 0 && (
          <div className="welcome-recent">
            <div className="welcome-recent-title">最近会话</div>
            {recentSessions.map(s => (
              <button key={s.id} className="welcome-recent-row" onClick={() => onOpenSession(s.id)} title={s.title || s.id}>
                <span className="welcome-recent-name">{s.title || '新对话'}</span>
                <span className="welcome-recent-time">{relTime(s.updatedAt)}</span>
              </button>
            ))}
          </div>
        )}
      </div>
    </div>
  )
}
