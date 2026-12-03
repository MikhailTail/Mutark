/** 通信流 —— mailbox 消息时间线 */

import { useTeamComms } from '../../stores/teamStore'

export function CommFeed() {
  const comms = useTeamComms()

  return (
    <div className="comm-feed">
      <h4>通信流</h4>
      <div className="comm-list">
        {comms.length === 0 && <div className="empty">暂无消息</div>}
        {comms.slice(-50).map(c => (
          <div key={c.messageId} className={`comm-item comm-${c.type}`}>
            <span className="comm-from">{c.from}</span>
            <span className="comm-arrow">→</span>
            <span className="comm-to">{c.to === '*' ? '全体' : c.to}</span>
            <span className="comm-type">{c.type}</span>
            <div className="comm-summary">{c.summary}</div>
          </div>
        ))}
      </div>
    </div>
  )
}
