/**
 * AskUserQuestion 弹窗 —— 模型向用户提结构化问题（照搬 cc-haha）
 *
 * 与 AskUserCard 的差异：以居中弹窗形式呈现（覆盖层），适合需要强打断的场景。
 * 当前主流程使用内嵌的 AskUserCard；本弹窗保留为可选的模态呈现。
 */

import type { AskPrompt } from '../../stores/sessionStore'

export function AskUserDialog({
  prompt,
  onSubmit,
  onCancel,
}: {
  prompt: AskPrompt
  onSubmit: (answers: Array<{ question: string; answer: string }>) => void
  onCancel: () => void
}) {
  return (
    <div className="ask-overlay" onClick={onCancel}>
      <div className="ask-dialog" onClick={e => e.stopPropagation()}>
        <div className="ask-head">
          <h3>Mutark 需要你的输入</h3>
          <button className="ask-close" onClick={onCancel} aria-label="关闭">
            ✕
          </button>
        </div>
        <div className="ask-body">
          {prompt.questions.map((q, i) => (
            <div key={i} className="ask-q">
              <div className="ask-q-title">{q.question}</div>
              {q.options && q.options.length > 0 && (
                <div className="ask-options">
                  {q.options.map(opt => (
                    <button
                      key={opt.label}
                      className="ask-option"
                      title={opt.description}
                      onClick={() => onSubmit([{ question: q.question, answer: opt.label }])}
                    >
                      <span className="ask-opt-label">{opt.label}</span>
                      {opt.description && <span className="ask-opt-desc">{opt.description}</span>}
                    </button>
                  ))}
                </div>
              )}
            </div>
          ))}
        </div>
      </div>
    </div>
  )
}
