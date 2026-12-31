import type { DiagramId, Lang } from '../types'

interface ArchDiagramProps {
  id: DiagramId
  lang: Lang
}

/** Shared SVG arrowhead marker defs */
function ArrowDefs({ prefix }: { prefix: string }) {
  return (
    <defs>
      <marker id={`${prefix}-arr`} viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6.5" markerHeight="6.5" orient="auto-start-reverse">
        <path d="M 1.5 1.8 L 8.5 5 L 1.5 8.2 z" className="dg-arrow-head" />
      </marker>
      <marker id={`${prefix}-arr-acc`} viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6.5" markerHeight="6.5" orient="auto-start-reverse">
        <path d="M 1.5 1.8 L 8.5 5 L 1.5 8.2 z" className="dg-arrow-head-acc" />
      </marker>
      <marker id={`${prefix}-arr-grn`} viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6.5" markerHeight="6.5" orient="auto-start-reverse">
        <path d="M 1.5 1.8 L 8.5 5 L 1.5 8.2 z" className="dg-arrow-head-grn" />
      </marker>
      <marker id={`${prefix}-arr-amb`} viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6.5" markerHeight="6.5" orient="auto-start-reverse">
        <path d="M 1.5 1.8 L 8.5 5 L 1.5 8.2 z" className="dg-arrow-head-amb" />
      </marker>
    </defs>
  )
}

/** 1. Mutark 全栈系统总架构图 */
function SystemOverviewSvg({ zh }: { zh: boolean }) {
  return (
    <svg viewBox="0 0 820 468" className="dg-svg" role="img" aria-label={zh ? 'Mutark 全栈系统架构图' : 'Mutark Full-Stack System Architecture'}>
      <ArrowDefs prefix="sys" />

      {/* Layer 1: Surfaces */}
      <rect x="16" y="14" width="788" height="92" rx="12" className="dg-zone dg-zone-blue" />
      <text x="30" y="34" className="dg-zone-lbl">{zh ? '01 · 交互入口层（4 种工作形态）' : '01 · INTERACTION SURFACES'}</text>

      <g transform="translate(30, 44)">
        <rect width="176" height="48" rx="9" className="dg-node dg-node-primary" />
        <text x="12" y="21" className="dg-n-title">{zh ? 'Mutark 桌面应用' : 'Mutark Desktop'}</text>
        <text x="12" y="37" className="dg-n-sub">React 19 · Zustand · PTY</text>
      </g>
      <g transform="translate(222, 44)">
        <rect width="176" height="48" rx="9" className="dg-node" />
        <text x="12" y="21" className="dg-n-title">{zh ? 'Mutark CLI' : 'Mutark CLI'}</text>
        <text x="12" y="37" className="dg-n-sub">mutark / mtk · REPL · -p</text>
      </g>
      <g transform="translate(414, 44)">
        <rect width="176" height="48" rx="9" className="dg-node" />
        <text x="12" y="21" className="dg-n-title">{zh ? '手机浏览器网页' : 'Mobile Web Browser'}</text>
        <text x="12" y="37" className="dg-n-sub">{zh ? 'Safari / Chrome · 免装 App' : 'Safari / Chrome · No App'}</text>
      </g>
      <g transform="translate(606, 44)">
        <rect width="184" height="48" rx="9" className="dg-node" />
        <text x="12" y="21" className="dg-n-title">{zh ? 'IM 平台与 Meta Muse' : 'IM Bots & Meta Muse'}</text>
        <text x="12" y="37" className="dg-n-sub">{zh ? 'QQ/飞书/企微/钉钉/Muse' : 'QQ/Feishu/WeCom/Muse'}</text>
      </g>

      {/* Arrows L1 -> L2 */}
      <line x1="118" y1="92" x2="118" y2="128" className="dg-line-acc" markerEnd="url(#sys-arr-acc)" />
      <line x1="310" y1="92" x2="310" y2="128" className="dg-line" markerEnd="url(#sys-arr)" />
      <line x1="502" y1="92" x2="502" y2="128" className="dg-line-grn" markerEnd="url(#sys-arr-grn)" />
      <line x1="698" y1="92" x2="698" y2="128" className="dg-line" markerEnd="url(#sys-arr)" />

      {/* Layer 2: Host & Edge Transport */}
      <rect x="16" y="130" width="788" height="84" rx="12" className="dg-zone dg-zone-neutral" />
      <text x="30" y="150" className="dg-zone-lbl">{zh ? '02 · Electron 42 宿主与安全通道层' : '02 · ELECTRON 42 HOST & EDGE TRANSPORT'}</text>

      <g transform="translate(30, 160)">
        <rect width="184" height="42" rx="8" className="dg-node" />
        <text x="11" y="18" className="dg-n-title">{zh ? 'Electron 主进程 / IPC' : 'Electron Main / IPC'}</text>
        <text x="11" y="33" className="dg-n-sub">mutark://app · Webview · Tray</text>
      </g>
      <g transform="translate(228, 160)">
        <rect width="176" height="42" rx="8" className="dg-node" />
        <text x="11" y="18" className="dg-n-title">{zh ? 'PTY 终端与 CLI Shim' : 'PTY & CLI PATH Shim'}</text>
        <text x="11" y="33" className="dg-n-sub">node-pty · ~/.mutark/bin</text>
      </g>
      <g transform="translate(418, 160)">
        <rect width="182" height="42" rx="8" className="dg-node dg-node-green" />
        <text x="11" y="18" className="dg-n-title">{zh ? '随包 cloudflared 隧道' : 'Bundled cloudflared'}</text>
        <text x="11" y="33" className="dg-n-sub">{zh ? '代理穿透桥 · 探活防休眠' : 'Proxy Bridge · KeepAwake'}</text>
      </g>
      <g transform="translate(614, 160)">
        <rect width="176" height="42" rx="8" className="dg-node" />
        <text x="11" y="18" className="dg-n-title">{zh ? '官方长连接 / MCP' : 'IM Stream / MCP'}</text>
        <text x="11" y="33" className="dg-n-sub">{zh ? '免公网 IP · OAuth 2.1' : 'No Public IP · OAuth 2.1'}</text>
      </g>

      {/* Arrows L2 -> L3 */}
      <line x1="122" y1="202" x2="122" y2="238" className="dg-line-acc" markerEnd="url(#sys-arr-acc)" />
      <line x1="316" y1="202" x2="316" y2="238" className="dg-line" markerEnd="url(#sys-arr)" />
      <line x1="509" y1="202" x2="509" y2="238" className="dg-line-grn" markerEnd="url(#sys-arr-grn)" />
      <line x1="702" y1="202" x2="702" y2="238" className="dg-line" markerEnd="url(#sys-arr)" />

      {/* Layer 3: Standalone Agent Runtime */}
      <rect x="16" y="240" width="788" height="122" rx="12" className="dg-zone dg-zone-indigo" />
      <text x="30" y="260" className="dg-zone-lbl">{zh ? '03 · 独立单文件 Agent Runtime（Bun / mutark-runtime.exe）' : '03 · STANDALONE AGENT RUNTIME (BUN / mutark-runtime.exe)'}</text>

      {/* Row 3a: Gateways */}
      <g transform="translate(30, 270)">
        <rect width="246" height="36" rx="7" className="dg-node" />
        <text x="10" y="16" className="dg-n-title">{zh ? '主 HTTP/WS 网关 (127.0.0.1)' : 'Main HTTP/WS (127.0.0.1)'}</text>
        <text x="10" y="29" className="dg-n-sub">MUTARK_TOKEN · Resumable WS</text>
      </g>
      <g transform="translate(290, 270)">
        <rect width="246" height="36" rx="7" className="dg-node dg-node-green" />
        <text x="10" y="16" className="dg-n-title">{zh ? '受限网页网关 (LAN / :17463)' : 'Restricted Web GW (:17463)'}</text>
        <text x="10" y="29" className="dg-n-sub">{zh ? '默认拒绝白名单 · ws-ticket · 脱敏' : 'Default-Deny · ws-ticket · Redact'}</text>
      </g>
      <g transform="translate(550, 270)">
        <rect width="240" height="36" rx="7" className="dg-node" />
        <text x="10" y="16" className="dg-n-title">{zh ? 'IM Supervisor & Muse (:17464)' : 'IM Supervisor & Muse (:17464)'}</text>
        <text x="10" y="29" className="dg-n-sub">{zh ? '独立子进程隔离 · 6 位配对门禁' : 'Isolated Workers · 6-Digit Gate'}</text>
      </g>

      {/* Row 3b: Core Engine */}
      <g transform="translate(30, 316)">
        <rect width="184" height="36" rx="7" className="dg-node dg-node-primary" />
        <text x="10" y="16" className="dg-n-title">{zh ? 'Agent Loop 状态机' : 'Agent Loop & Runner'}</text>
        <text x="10" y="29" className="dg-n-sub">{zh ? '统一 Anthropic IR · 热切模型' : 'Unified IR · Hot Model Switch'}</text>
      </g>
      <g transform="translate(226, 316)">
        <rect width="184" height="36" rx="7" className="dg-node" />
        <text x="10" y="16" className="dg-n-title">{zh ? 'Subagents & Swarm' : 'Subagents & Swarm'}</text>
        <text x="10" y="29" className="dg-n-sub">{zh ? 'worktree 隔离 · 蜂巢留言板' : 'Git worktree · Hive Board'}</text>
      </g>
      <g transform="translate(422, 316)">
        <rect width="184" height="36" rx="7" className="dg-node dg-node-amber" />
        <text x="10" y="16" className="dg-n-title">{zh ? '五层本地权限与安全' : '5-Layer Local Security'}</text>
        <text x="10" y="29" className="dg-n-sub">{zh ? '规则库 · 敏感路径 · 环境清洗' : 'Rules · Path Guard · Env Strip'}</text>
      </g>
      <g transform="translate(618, 316)">
        <rect width="172" height="36" rx="7" className="dg-node" />
        <text x="10" y="16" className="dg-n-title">{zh ? '工具链与 MCP 运行时' : 'Tools & MCP Runtime'}</text>
        <text x="10" y="29" className="dg-n-sub">MCP Apps · Browser · Voice</text>
      </g>

      {/* Arrows L3 -> L4 */}
      <line x1="210" y1="362" x2="210" y2="386" className="dg-line" markerEnd="url(#sys-arr)" />
      <line x1="410" y1="362" x2="410" y2="386" className="dg-line" markerEnd="url(#sys-arr)" />
      <line x1="610" y1="362" x2="610" y2="386" className="dg-line" markerEnd="url(#sys-arr)" />

      {/* Layer 4: Local Storage */}
      <rect x="16" y="388" width="788" height="66" rx="12" className="dg-zone dg-zone-neutral" />
      <text x="30" y="407" className="dg-zone-lbl">{zh ? '04 · 本机持久化与加密存储（~/.mutark/，全端共享零密钥外泄）' : '04 · LOCAL ENCRYPTED PERSISTENCE (~/.mutark/)'}</text>

      <g transform="translate(30, 415)">
        <rect width="184" height="29" rx="6" className="dg-pill-box" />
        <text x="92" y="19" textAnchor="middle" className="dg-pill-txt">events.jsonl + SQLite</text>
      </g>
      <g transform="translate(226, 415)">
        <rect width="184" height="29" rx="6" className="dg-pill-box" />
        <text x="92" y="19" textAnchor="middle" className="dg-pill-txt">AES-256-GCM (secret.key)</text>
      </g>
      <g transform="translate(422, 415)">
        <rect width="184" height="29" rx="6" className="dg-pill-box" />
        <text x="92" y="19" textAnchor="middle" className="dg-pill-txt">permission-rules.json</text>
      </g>
      <g transform="translate(618, 415)">
        <rect width="172" height="29" rx="6" className="dg-pill-box" />
        <text x="86" y="19" textAnchor="middle" className="dg-pill-txt">Skills · Plugins · MCP</text>
      </g>
    </svg>
  )
}

/** 1b. Mutark Agent Loop 完整执行流程图（严格核对 SessionRunner + AgentStateMachine + orchestrateTools 源码） */
function AgentLoopSvg({ zh }: { zh: boolean }) {
  return (
    <svg
      viewBox="0 0 820 714"
      className="dg-svg"
      role="img"
      aria-label={zh ? 'Mutark Agent Loop 完整执行流程图' : 'Mutark Complete Agent Loop Flowchart'}
    >
      <ArrowDefs prefix="loop" />

      {/* ── Band 1: Input Intake & Queueing (SessionRunner + UserInputQueue) ── */}
      <rect x="16" y="14" width="788" height="88" rx="12" className="dg-zone dg-zone-blue" />
      <text x="30" y="33" className="dg-zone-lbl">
        {zh
          ? '01 · 输入接入与排队调度（SessionRunner · UserInputQueue）'
          : '01 · INPUT INTAKE & QUEUING (SessionRunner · UserInputQueue)'}
      </text>

      <g transform="translate(30, 42)">
        <rect width="234" height="48" rx="9" className="dg-node" />
        <text x="11" y="20" className="dg-n-title">{zh ? '用户输入 / Swarm 唤醒' : 'User Input / Swarm Wake'}</text>
        <text x="11" y="36" className="dg-n-sub">Desktop · CLI · Mobile · IM · Board</text>
      </g>
      <line x1="264" y1="66" x2="290" y2="66" className="dg-line-acc" markerEnd="url(#loop-arr-acc)" />

      <g transform="translate(294, 42)">
        <rect width="232" height="48" rx="9" className="dg-node dg-node-primary" />
        <text x="11" y="20" className="dg-n-title">{zh ? '空闲直消 / 原子持久化排队' : 'Direct Fast-Path / Atomic Queue'}</text>
        <text x="11" y="36" className="dg-n-sub">consumeDirect() · pending-inputs.json</text>
      </g>
      <line x1="526" y1="66" x2="552" y2="66" className="dg-line-acc" markerEnd="url(#loop-arr-acc)" />

      <g transform="translate(556, 42)">
        <rect width="234" height="48" rx="9" className="dg-node" />
        <text x="11" y="20" className="dg-n-title">{zh ? '组装多模态块 & 落盘轮次' : 'Build Blocks & Log User Turn'}</text>
        <text x="11" y="36" className="dg-n-sub">Text · Img · PDF → events.jsonl</text>
      </g>

      {/* ── Band 2: Core Agent Loop (AgentStateMachine · runAgentTurn) ── */}
      <rect x="16" y="120" width="788" height="462" rx="12" className="dg-zone dg-zone-indigo" />
      <text x="30" y="139" className="dg-zone-lbl">
        {zh
          ? '02 · AGENT LOOP 核心状态机（AgentStateMachine.ts · for step = 0 .. maxSteps，默认不限步数）'
          : '02 · CORE AGENT LOOP (AgentStateMachine.ts · for step = 0 .. maxSteps, default ∞)'}
      </text>

      {/* Connector Band 1 -> Band 2 (drops at x=673 well right of Band 2 label, routes cleanly below label at y=153) */}
      <path d="M 673 90 V 153 H 162 V 164" className="dg-line-acc" markerEnd="url(#loop-arr-acc)" />
      <rect x="330" y="145" width="174" height="16" rx="5" className="dg-pill-box" />
      <text x="417" y="156" textAnchor="middle" className="dg-edge-lbl">status: building_context</text>

      {/* Row 2A: Pre-Model Prep & Compaction */}
      <g transform="translate(50, 168)">
        <rect width="224" height="58" rx="8" className="dg-node" />
        <text x="10" y="18" className="dg-n-title">{zh ? '中断检查 & 转向注入' : 'Abort Check & Steering'}</text>
        <text x="10" y="34" className="dg-n-sub">aborted? · beforeModelRequest()</text>
        <text x="10" y="49" className="dg-n-tag">{zh ? '消费 steer 队列 · 中止→interrupted' : 'Drain steer · Abort → interrupted'}</text>
      </g>
      <line x1="274" y1="197" x2="291" y2="197" className="dg-line-acc" markerEnd="url(#loop-arr-acc)" />

      <g transform="translate(295, 168)">
        <rect width="232" height="58" rx="8" className="dg-node dg-node-amber" />
        <text x="10" y="18" className="dg-n-title">{zh ? '上下文压缩 (compacting)' : 'Compaction (compacting)'}</text>
        <text x="10" y="34" className="dg-n-sub">{zh ? 'used > 0.8×Window · 4 步冷却' : 'used > 0.8×Window · 4-step cooldown'}</text>
        <text x="10" y="49" className="dg-n-tag-amb">{zh ? 'L1 截断(8K) + L2 摘要(不拆工具对)' : 'L1 Trunc(8K) + L2 Sum (pair-safe)'}</text>
      </g>
      <line x1="527" y1="197" x2="544" y2="197" className="dg-line-acc" markerEnd="url(#loop-arr-acc)" />

      <g transform="translate(548, 168)">
        <rect width="228" height="58" rx="8" className="dg-node dg-node-primary" />
        <text x="10" y="18" className="dg-n-title">{zh ? '动态热配置 & 配对修复' : 'Hot Config & Pair Sanitizer'}</text>
        <text x="10" y="34" className="dg-n-sub">getModel / Client / System / Reason</text>
        <text x="10" y="49" className="dg-n-tag">{zh ? 'sanitizeToolPairs() 防悬空 400' : 'sanitizeToolPairs() prevents 400'}</text>
      </g>

      {/* Connector 2A -> 2B */}
      <path d="M 662 226 V 239 H 217 V 249" className="dg-line-acc" markerEnd="url(#loop-arr-acc)" />

      {/* Row 2B: Model Streaming & Tool Call Branch */}
      <g transform="translate(50, 253)">
        <rect width="334" height="68" rx="8" className="dg-node dg-node-primary" />
        <text x="11" y="19" className="dg-n-title">{zh ? '流式调用统一 IR 模型 (model_streaming)' : 'Stream Unified IR Model (model_streaming)'}</text>
        <text x="11" y="36" className="dg-n-sub">activeModelClient.stream(req) → Anthropic / OpenAI</text>
        <text x="11" y="51" className="dg-n-sub">
          {zh ? '瞬态 WS content_delta · 落盘 assistant_message + usage' : 'Transient WS deltas · Persist assistant_message + usage'}
        </text>
      </g>
      <line x1="384" y1="287" x2="402" y2="287" className="dg-line-acc" markerEnd="url(#loop-arr-acc)" />

      <g transform="translate(406, 253)">
        <rect width="166" height="68" rx="8" className="dg-node" />
        <text x="11" y="19" className="dg-n-title">{zh ? '工具调用分支' : 'Tool Call Branch'}</text>
        <text x="11" y="36" className="dg-n-sub">toolCalls.length &gt; 0 ?</text>
        <text x="11" y="52" className="dg-n-tag">{zh ? '有调用↓ · 0/错→退出' : 'Yes ↓ Gate · 0/Err →'}</text>
      </g>
      <line x1="572" y1="287" x2="590" y2="287" className="dg-line-grn" markerEnd="url(#loop-arr-grn)" />

      <g transform="translate(594, 253)">
        <rect width="182" height="68" rx="8" className="dg-node dg-node-green" />
        <text x="10" y="19" className="dg-n-title">{zh ? '回合退出终态' : 'Turn Exit Outcomes'}</text>
        <text x="10" y="36" className="dg-n-sub">{zh ? '0 调用 → status: done' : '0 calls → status: done'}</text>
        <text x="10" y="52" className="dg-n-tag-grn">{zh ? '错→failed · 止→interrupted' : 'Err→failed · Abort→interrupted'}</text>
      </g>

      {/* Connector 2B -> 2C */}
      <path d="M 489 321 V 334 H 161 V 343" className="dg-line-acc" markerEnd="url(#loop-arr-acc)" />
      <rect x="288" y="326" width="106" height="16" rx="5" className="dg-pill-box" />
      <text x="341" y="337" textAnchor="middle" className="dg-edge-lbl">toolCalls &gt; 0</text>

      {/* Row 2C: Schema Validation & 7-Level Permission Gate */}
      <g transform="translate(50, 347)">
        <rect width="222" height="82" rx="8" className="dg-node" />
        <text x="10" y="19" className="dg-n-title">{zh ? '参数校验 & 安全静态扫描' : 'Schema & Security Scan'}</text>
        <text x="10" y="36" className="dg-n-sub">• __parseError &amp; Zod safeParse</text>
        <text x="10" y="52" className="dg-n-sub">{zh ? '• Bash → shellAnalyzer.ts 解析' : '• Bash → shellAnalyzer.ts'}</text>
        <text x="10" y="68" className="dg-n-sub">{zh ? '• 文件 → sensitivePaths.ts 检查' : '• File → sensitivePaths.ts'}</text>
      </g>
      <line x1="272" y1="388" x2="289" y2="388" className="dg-line-amb" markerEnd="url(#loop-arr-amb)" />

      <g transform="translate(293, 347)">
        <rect width="236" height="82" rx="8" className="dg-node dg-node-amber" />
        <text x="10" y="19" className="dg-n-title">{zh ? 'decidePermission() 裁定' : 'decidePermission() Gate'}</text>
        <text x="10" y="36" className="dg-n-sub">{zh ? '1. 硬禁 / deny 规则 → deny' : '1. HardDeny / deny → deny'}</text>
        <text x="10" y="52" className="dg-n-sub">{zh ? '2. risky 命令 → 强制 ask(禁穿透)' : '2. risky shell → forced ask'}</text>
        <text x="10" y="68" className="dg-n-sub">{zh ? '3. ask → 只读/allow → 模式回落' : '3. ask → RO/allow → mode'}</text>
      </g>
      <line x1="529" y1="388" x2="554" y2="388" className="dg-line-amb" markerEnd="url(#loop-arr-amb)" />
      <text x="541" y="381" textAnchor="middle" className="dg-edge-lbl-amb">ask</text>

      <g transform="translate(558, 347)">
        <rect width="218" height="82" rx="8" className="dg-node dg-node-amber" />
        <text x="10" y="19" className="dg-n-title">{zh ? '人工审批挂起' : 'Human Approval Wait'}</text>
        <text x="10" y="35" className="dg-n-tag-amb">status: awaiting_permission</text>
        <text x="10" y="51" className="dg-n-sub">{zh ? '桌面 / 手机网页 / IM · 5m 超时' : 'Desktop · Mobile · IM · 5m TTL'}</text>
        <text x="10" y="67" className="dg-n-sub">{zh ? '可选本会话/永久记住非高危规则' : 'Session / Persistent rule save'}</text>
      </g>

      {/* Connector 2C -> 2D */}
      <path d="M 411 429 V 443 H 253 V 453" className="dg-line-acc" markerEnd="url(#loop-arr-acc)" />
      <path d="M 667 429 V 443 H 411" className="dg-line-amb" />
      <rect x="284" y="435" width="122" height="16" rx="4" className="dg-pill-box" />
      <text x="345" y="446" textAnchor="middle" className="dg-edge-lbl">{zh ? 'allow / 已批准' : 'allow / approved'}</text>

      {/* Row 2D: Staged Tool Execution & Result Feedback */}
      <g transform="translate(50, 457)">
        <rect width="406" height="90" rx="8" className="dg-node dg-node-primary" />
        <text x="11" y="19" className="dg-n-title">{zh ? '分阶段工具编排执行 (dispatching_tools)' : 'Staged Tool Execution (dispatching_tools)'}</text>
        <text x="11" y="37" className="dg-n-sub">
          {zh ? '• read_batch：相邻只读工具并行执行（默认并发上限 8）' : '• read_batch: Adjacent read-only calls in parallel (max 8)'}
        </text>
        <text x="11" y="54" className="dg-n-sub">
          {zh ? '• serial 栅栏：Write / Edit / Bash / AskUser / ExitPlan 独占串行' : '• serial fence: Write / Edit / Bash / AskUser / ExitPlan'}
        </text>
        <text x="11" y="71" className="dg-n-sub">
          {zh ? '• 写前 checkpoints(Undo) · Bash 清洗密钥 · 瞬态 tool_preview' : '• Pre-write checkpoints (Undo) · childEnv strip · tool_preview'}
        </text>
      </g>
      <line x1="456" y1="502" x2="476" y2="502" className="dg-line-acc" markerEnd="url(#loop-arr-acc)" />

      <g transform="translate(480, 457)">
        <rect width="296" height="90" rx="8" className="dg-node" />
        <text x="11" y="19" className="dg-n-title">{zh ? '结果回填 & 终局判定' : 'Result Feedback & Terminal Gate'}</text>
        <text x="11" y="37" className="dg-n-sub">
          {zh ? '• 按原序汇总 tool_result (含 deny / invalid)' : '• Sort tool_results (incl. deny / invalid)'}
        </text>
        <text x="11" y="54" className="dg-n-sub">
          {zh ? '• 追加 user 消息 (+ 截图 / AskUser 图片块)' : '• Append user msg (+ screenshot / Ask imgs)'}
        </text>
        <text x="11" y="71" className="dg-n-tag-grn">
          {zh ? '• 命中 terminal (swarm_wait) → park 退出' : '• Hit terminal (swarm_wait) → park exit'}
        </text>
      </g>

      {/* LEFT LOOP-BACK HIGHWAY (x=32, zero crossings!) */}
      <path d="M 628 547 V 566 H 32 V 197 H 46" className="dg-line-acc" markerEnd="url(#loop-arr-acc)" />
      <rect x="224" y="558" width="248" height="16" rx="5" className="dg-pill-box" />
      <text x="348" y="569" textAnchor="middle" className="dg-edge-lbl">
        {zh ? '非终局 → 进入下一迭代 (step + 1)' : 'Non-terminal → Next iteration (step + 1)'}
      </text>

      {/* ── Band 3: Post-Turn Convergence, Persistence & Queue Pump ── */}
      <rect x="16" y="600" width="788" height="100" rx="12" className="dg-zone dg-zone-green-bg" />
      <text x="30" y="618" className="dg-zone-lbl">
        {zh
          ? '03 · 回合收敛、事件持久化与队列泵（SessionRunner.finally · SessionManager）'
          : '03 · POST-TURN CONVERGENCE, PERSISTENCE & QUEUE PUMP'}
      </text>

      {/* RIGHT TURN-EXIT HIGHWAY (x=792 drops cleanly to y=628 below Band 3 label, zero crossings!) */}
      <path d="M 776 287 H 792 V 628 H 152 V 638" className="dg-line-grn" markerEnd="url(#loop-arr-grn)" />
      <path d="M 776 502 H 792" className="dg-line-grn" />
      <rect x="528" y="620" width="214" height="16" rx="5" className="dg-pill-box" />
      <text x="635" y="631" textAnchor="middle" className="dg-edge-lbl-grn">
        {zh ? 'done / idle / failed / terminal' : 'done / idle / failed / terminal'}
      </text>

      <g transform="translate(30, 642)">
        <rect width="244" height="46" rx="8" className="dg-node" />
        <text x="10" y="18" className="dg-n-title">{zh ? '复位 & 串行落盘刷新' : 'Reset & Flush EventLog'}</text>
        <text x="10" y="34" className="dg-n-sub">running=false · events.jsonl + SQLite</text>
      </g>
      <line x1="274" y1="665" x2="286" y2="665" className="dg-line-grn" markerEnd="url(#loop-arr-grn)" />

      <g transform="translate(288, 642)">
        <rect width="244" height="46" rx="8" className="dg-node" />
        <text x="10" y="18" className="dg-n-title">{zh ? 'Hook & 队列泵 (pumpQueue)' : 'Hooks & Queue Pump'}</text>
        <text x="10" y="34" className="dg-n-sub">{zh ? 'turnEndHooks · 消费下一待发消息' : 'turnEndHooks · Pump next input'}</text>
      </g>
      <line x1="532" y1="665" x2="544" y2="665" className="dg-line-grn" markerEnd="url(#loop-arr-grn)" />

      <g transform="translate(546, 642)">
        <rect width="244" height="46" rx="8" className="dg-node dg-node-green" />
        <text x="10" y="18" className="dg-n-title">{zh ? '后台记忆提取 & 重连恢复' : 'Auto-Memory & WS Replay'}</text>
        <text x="10" y="34" className="dg-n-sub">{zh ? 'idle 异步 extractMemories · seq 补帧' : 'Idle extractMemories · seq replay'}</text>
      </g>
    </svg>
  )
}

/** 2. 内嵌 PTY 终端与单一二进制 CLI 架构图 */
function TerminalCliSvg({ zh }: { zh: boolean }) {
  return (
    <svg viewBox="0 0 820 306" className="dg-svg" role="img" aria-label={zh ? 'Mutark 终端与 CLI 架构图' : 'Mutark PTY Terminal & CLI Architecture'}>
      <ArrowDefs prefix="cli" />

      {/* Col 1: Desktop UI */}
      <rect x="16" y="16" width="218" height="274" rx="12" className="dg-zone dg-zone-blue" />
      <text x="28" y="36" className="dg-zone-lbl">{zh ? '桌面端 Renderer' : 'DESKTOP RENDERER'}</text>

      <g transform="translate(28, 48)">
        <rect width="194" height="44" rx="8" className="dg-node" />
        <text x="11" y="19" className="dg-n-title">{zh ? '底部 / 右侧双停靠终端' : 'Bottom / Right Dock'}</text>
        <text x="11" y="34" className="dg-n-sub">{zh ? 'Ctrl+` 呼出 · 多标签页' : 'Ctrl+` Toggle · Multi-Tab'}</text>
      </g>
      <g transform="translate(28, 104)">
        <rect width="194" height="48" rx="8" className="dg-node dg-node-primary" />
        <text x="11" y="19" className="dg-n-title">xterm.js Registry</text>
        <text x="11" y="34" className="dg-n-sub">{zh ? '实例脱离组件周期，切换不丢日志' : 'Preserves buffer across dock swaps'}</text>
      </g>
      <g transform="translate(28, 164)">
        <rect width="194" height="44" rx="8" className="dg-node" />
        <text x="11" y="19" className="dg-n-title">{zh ? '设置 → 终端与 CLI' : 'Settings → Terminal & CLI'}</text>
        <text x="11" y="34" className="dg-n-sub">{zh ? 'Shell 选择 · 一键写用户 PATH' : 'Shell Picker · One-Click PATH'}</text>
      </g>
      <g transform="translate(28, 220)">
        <rect width="194" height="54" rx="8" className="dg-node" />
        <text x="11" y="19" className="dg-n-title">{zh ? '外部任意宿主机终端' : 'External Host Shells'}</text>
        <text x="11" y="35" className="dg-n-sub">Windows Terminal / PowerShell</text>
        <text x="11" y="48" className="dg-n-sub">CMD / Git Bash → mutark · mtk</text>
      </g>

      {/* Col 2: Electron Main */}
      <rect x="266" y="16" width="236" height="274" rx="12" className="dg-zone dg-zone-neutral" />
      <text x="278" y="36" className="dg-zone-lbl">{zh ? 'Electron 主进程服务' : 'ELECTRON MAIN SERVICES'}</text>

      <g transform="translate(278, 56)">
        <rect width="212" height="72" rx="8" className="dg-node dg-node-primary" />
        <text x="11" y="21" className="dg-n-title">ElectronTerminalService</text>
        <text x="11" y="38" className="dg-n-sub">node-pty (ConPTY) · Owner Guard</text>
        <text x="11" y="54" className="dg-n-sub">{zh ? '流式输出 / Resize / 焦点隔离' : 'Stream I/O · Resize · Focus Guard'}</text>
      </g>
      <g transform="translate(278, 154)">
        <rect width="212" height="58" rx="8" className="dg-node" />
        <text x="11" y="20" className="dg-n-title">CliShimService</text>
        <text x="11" y="36" className="dg-n-sub">{zh ? '生成 ~/.mutark/bin 命令垫片' : 'Generates ~/.mutark/bin shims'}</text>
        <text x="11" y="50" className="dg-n-sub">mutark.cmd · mtk.cmd · HKCU PATH</text>
      </g>
      <g transform="translate(278, 228)">
        <rect width="212" height="46" rx="8" className="dg-pill-box" />
        <text x="106" y="20" textAnchor="middle" className="dg-n-title">~/.mutark/bin/</text>
        <text x="106" y="36" textAnchor="middle" className="dg-n-sub">{zh ? '内嵌终端自动前置注入 PATH' : 'Auto-prepended in built-in PTY'}</text>
      </g>

      {/* Col 3: Unified Runtime Binary + Disk */}
      <rect x="534" y="16" width="270" height="162" rx="12" className="dg-zone dg-zone-indigo" />
      <text x="546" y="36" className="dg-zone-lbl">{zh ? '单一合并二进制 mutark-runtime.exe' : 'UNIFIED BINARY mutark-runtime.exe'}</text>

      <g transform="translate(546, 48)">
        <rect width="246" height="36" rx="7" className="dg-node" />
        <text x="10" y="16" className="dg-n-title">{zh ? 'Desktop Server 模式' : 'Desktop Server Mode'}</text>
        <text x="10" y="29" className="dg-n-sub">HTTP + WS + IM Supervisor</text>
      </g>
      <g transform="translate(546, 92)">
        <rect width="246" height="36" rx="7" className="dg-node dg-node-primary" />
        <text x="10" y="16" className="dg-n-title">{zh ? 'CLI 模式 (--cli)' : 'CLI Mode (--cli)'}</text>
        <text x="10" y="29" className="dg-n-sub">{zh ? '交互 REPL · -p 管道 · doctor 探针' : 'REPL · -p Pipe · doctor --probe'}</text>
      </g>
      <g transform="translate(546, 136)">
        <rect width="246" height="32" rx="7" className="dg-pill-box" />
        <text x="123" y="20" textAnchor="middle" className="dg-pill-txt">{zh ? '共享 SessionRunner / Tools / MCP' : 'Shared SessionRunner / Tools / MCP'}</text>
      </g>

      {/* Shared Disk */}
      <rect x="534" y="194" width="270" height="96" rx="12" className="dg-zone dg-zone-neutral" />
      <text x="546" y="213" className="dg-zone-lbl">{zh ? '共享本机状态 (~/.mutark/)' : 'SHARED LOCAL DATA (~/.mutark/)'}</text>
      <g transform="translate(546, 223)">
        <rect width="246" height="26" rx="6" className="dg-pill-box" />
        <text x="123" y="17" textAnchor="middle" className="dg-pill-txt">sessions/events.jsonl + sessions.db</text>
      </g>
      <g transform="translate(546, 255)">
        <rect width="246" height="26" rx="6" className="dg-pill-box" />
        <text x="123" y="17" textAnchor="middle" className="dg-pill-txt">provider-catalog · rules · skills · mcp</text>
      </g>

      {/* Arrows */}
      <line x1="222" y1="126" x2="274" y2="92" className="dg-line-acc" markerEnd="url(#cli-arr-acc)" markerStart="url(#cli-arr-acc)" />
      <text x="249" y="96" textAnchor="middle" className="dg-edge-lbl">IPC</text>
      <line x1="222" y1="186" x2="274" y2="186" className="dg-line" markerEnd="url(#cli-arr)" />
      <line x1="222" y1="250" x2="274" y2="250" className="dg-line" markerEnd="url(#cli-arr)" />
      <line x1="384" y1="128" x2="384" y2="150" className="dg-line-dash" />
      <path d="M 490 250 H 513 V 110 H 542" className="dg-line-acc" markerEnd="url(#cli-arr-acc)" />
      <rect x="498" y="166" width="30" height="14" rx="4" className="dg-pill-box" />
      <text x="513" y="176" textAnchor="middle" className="dg-edge-lbl">--cli</text>
      <line x1="669" y1="178" x2="669" y2="192" className="dg-line" markerEnd="url(#cli-arr)" markerStart="url(#cli-arr)" />
    </svg>
  )
}

/** 3. 手机浏览器双通道远程连接与受限网关架构图 */
function MobileConnectSvg({ zh }: { zh: boolean }) {
  return (
    <svg viewBox="0 0 820 338" className="dg-svg" role="img" aria-label={zh ? 'Mutark 手机网页远程连接架构图' : 'Mutark Mobile Web Remote Architecture'}>
      <ArrowDefs prefix="mob" />

      {/* Col 1: Phone Browser */}
      <rect x="16" y="16" width="212" height="306" rx="12" className="dg-zone dg-zone-blue" />
      <text x="28" y="36" className="dg-zone-lbl">{zh ? '手机/平板浏览器（免装 App）' : 'MOBILE BROWSER (NO APP)'}</text>

      <g transform="translate(28, 48)">
        <rect width="188" height="46" rx="8" className="dg-node" />
        <text x="10" y="19" className="dg-n-title">{zh ? '局域网扫码入口' : 'LAN QR Entry'}</text>
        <text x="10" y="35" className="dg-n-sub">{zh ? '同一 Wi-Fi · 一次性配对码' : 'Same Wi-Fi · 5-min QR'}</text>
      </g>
      <g transform="translate(28, 108)">
        <rect width="188" height="46" rx="8" className="dg-node dg-node-green" />
        <text x="10" y="19" className="dg-n-title">{zh ? '外出连接入口 (/remote)' : 'Remote Entry (/remote)'}</text>
        <text x="10" y="35" className="dg-n-sub">{zh ? '首帧擦除 #pair= · ws-ticket' : 'Scrubs #pair= · ws-ticket'}</text>
      </g>
      <g transform="translate(28, 170)">
        <rect width="188" height="62" rx="8" className="dg-node dg-node-primary" />
        <text x="10" y="19" className="dg-n-title">{zh ? '自适应网页值守 UI' : 'Responsive Web Shell'}</text>
        <text x="10" y="35" className="dg-n-sub">{zh ? '手机单栈 / 平板分栏 · 明暗主题' : 'Phone Stack / Tablet Split'}</text>
        <text x="10" y="50" className="dg-n-sub">{zh ? '拇指审批 Dock · 兼容无痕模式' : 'Thumb Dock · Private Browsing'}</text>
      </g>
      <g transform="translate(28, 246)">
        <rect width="188" height="62" rx="8" className="dg-node" />
        <text x="10" y="19" className="dg-n-title">{zh ? '可续传 WS 客户端' : 'Resumable WS Client'}</text>
        <text x="10" y="35" className="dg-n-sub">streamId · ack · cseq</text>
        <text x="10" y="50" className="dg-n-sub">{zh ? '3s/10s 断线防抖 · 零 API Key' : '3s/10s Debounce · Zero Keys'}</text>
      </g>

      {/* Col 2: Edge & Electron Tunnel */}
      <rect x="256" y="16" width="234" height="306" rx="12" className="dg-zone dg-zone-green-bg" />
      <text x="268" y="36" className="dg-zone-lbl">{zh ? '隧道与 Electron 守护层' : 'TUNNEL & ELECTRON GUARD'}</text>

      <g transform="translate(268, 50)">
        <rect width="210" height="44" rx="8" className="dg-pill-box" />
        <text x="105" y="19" textAnchor="middle" className="dg-n-title">{zh ? '局域网直连通路' : 'Direct LAN Path'}</text>
        <text x="105" y="34" textAnchor="middle" className="dg-n-sub">{zh ? '零中转低延迟 · Wi-Fi 漂移诊断' : 'Zero Relay · LAN IP Diagnostic'}</text>
      </g>

      <g transform="translate(268, 110)">
        <rect width="210" height="52" rx="8" className="dg-node dg-node-green" />
        <text x="10" y="19" className="dg-n-title">Cloudflare Edge Tunnel</text>
        <text x="10" y="35" className="dg-n-sub">Quick (*.trycloudflare.com)</text>
        <text x="10" y="47" className="dg-n-sub">Named Tunnel ({zh ? '固定自定义域名' : 'Custom Domain'})</text>
      </g>

      <g transform="translate(268, 178)">
        <rect width="210" height="60" rx="8" className="dg-node" />
        <text x="10" y="19" className="dg-n-title">PublicAccessManager</text>
        <text x="10" y="35" className="dg-n-sub">{zh ? '随包 cloudflared · 本地代理桥' : 'Bundled cloudflared · Proxy Bridge'}</text>
        <text x="10" y="50" className="dg-n-sub">{zh ? '休眠唤醒自检 · 防休眠锁 · 探活' : 'Wake Probe · KeepAwake · Health'}</text>
      </g>

      <g transform="translate(268, 254)">
        <rect width="210" height="54" rx="8" className="dg-node dg-node-amber" />
        <text x="10" y="19" className="dg-n-title">{zh ? '桌面人工审批门禁' : 'Desktop Approval Gate'}</text>
        <text x="10" y="35" className="dg-n-sub">{zh ? '展示设备名 / IP / 操作系统' : 'Device Name · IP · OS Live View'}</text>
        <text x="10" y="48" className="dg-n-sub">{zh ? '单设备随时一键撤销断流' : 'Instant Single-Device Revoke'}</text>
      </g>

      {/* Col 3: Runtime Isolated Gateways */}
      <rect x="518" y="16" width="286" height="306" rx="12" className="dg-zone dg-zone-indigo" />
      <text x="530" y="36" className="dg-zone-lbl">{zh ? 'Runtime 双监听安全隔离' : 'RUNTIME ISOLATED GATEWAYS'}</text>

      <g transform="translate(530, 50)">
        <rect width="262" height="50" rx="8" className="dg-node" />
        <text x="10" y="19" className="dg-n-title">{zh ? '局域网受限网页监听' : 'Restricted LAN Web Listener'}</text>
        <text x="10" y="35" className="dg-n-sub">h5AccessPolicy · {zh ? '静态 H5 托管' : 'Static Web Host'}</text>
      </g>
      <g transform="translate(530, 112)">
        <rect width="262" height="62" rx="8" className="dg-node dg-node-green" />
        <text x="10" y="19" className="dg-n-title">{zh ? '独立公网受限网关 (:17463)' : 'Public Restricted GW (:17463)'}</text>
        <text x="10" y="35" className="dg-n-sub">{zh ? '永不映射主服务端口 · 默认拒绝白名单' : 'Never exposes main port · Default-deny'}</text>
        <text x="10" y="50" className="dg-n-sub">{zh ? '禁止改权限规则 · 响应全量脱敏' : 'Read-only rules · Sanitized responses'}</text>
      </g>
      <g transform="translate(530, 188)">
        <rect width="262" height="52" rx="8" className="dg-node dg-node-primary" />
        <text x="10" y="19" className="dg-n-title">Resumable WS Stream</text>
        <text x="10" y="35" className="dg-n-sub">{zh ? '3 分钟断线帧缓冲 · cseq 幂等去重' : '3-min replay buffer · cseq dedup'}</text>
      </g>
      <g transform="translate(530, 254)">
        <rect width="262" height="54" rx="8" className="dg-node" />
        <text x="10" y="19" className="dg-n-title">SessionManager &amp; Main (127.0.0.1)</text>
        <text x="10" y="35" className="dg-n-sub">{zh ? '多端实时同步 · 锁屏不中断运行回合' : 'Live sync · Never kills active turn'}</text>
      </g>

      {/* Arrows */}
      <line x1="216" y1="71" x2="264" y2="71" className="dg-line" markerEnd="url(#mob-arr)" />
      <line x1="478" y1="71" x2="526" y2="71" className="dg-line" markerEnd="url(#mob-arr)" />
      <line x1="216" y1="131" x2="264" y2="131" className="dg-line-grn" markerEnd="url(#mob-arr-grn)" />
      <line x1="373" y1="162" x2="373" y2="174" className="dg-line-grn" markerEnd="url(#mob-arr-grn)" />
      <path d="M 478 202 H 502 V 144 H 526" className="dg-line-grn" markerEnd="url(#mob-arr-grn)" />
      <line x1="478" y1="281" x2="526" y2="281" className="dg-line-acc" markerEnd="url(#mob-arr-acc)" markerStart="url(#mob-arr-acc)" />
      <line x1="661" y1="100" x2="661" y2="110" className="dg-line-dash" />
      <line x1="661" y1="174" x2="661" y2="184" className="dg-line-acc" markerEnd="url(#mob-arr-acc)" />
      <line x1="661" y1="240" x2="661" y2="250" className="dg-line-acc" markerEnd="url(#mob-arr-acc)" />
    </svg>
  )
}

/** 4. IM 独立子进程守护与 Meta Muse Remote MCP 架构图 */
function ImMuseSvg({ zh }: { zh: boolean }) {
  return (
    <svg viewBox="0 0 820 314" className="dg-svg" role="img" aria-label={zh ? 'Mutark IM 平台与 Meta Muse MCP 架构图' : 'Mutark IM & Meta Muse MCP Architecture'}>
      <ArrowDefs prefix="im" />

      {/* Col 1: External Platforms */}
      <rect x="16" y="16" width="218" height="282" rx="12" className="dg-zone dg-zone-blue" />
      <text x="28" y="36" className="dg-zone-lbl">{zh ? '外部 IM 与云端智能体' : 'IM PLATFORMS & MUSE'}</text>

      <g transform="translate(28, 48)">
        <rect width="194" height="106" rx="8" className="dg-node" />
        <text x="11" y="20" className="dg-n-title">{zh ? '7 大主流 IM 平台' : '7 IM Platforms'}</text>
        <text x="11" y="39" className="dg-n-sub">{zh ? 'QQ 机器人 · 微信 · 企业微信' : 'QQ Bot · WeChat · WeCom'}</text>
        <text x="11" y="55" className="dg-n-sub">{zh ? '钉钉 Stream · 飞书 CardKit' : 'DingTalk · Feishu CardKit'}</text>
        <text x="11" y="71" className="dg-n-sub">Telegram · Slack Socket</text>
        <text x="11" y="92" className="dg-n-tag">{zh ? '官方长连接 · 零公网端口' : 'Long-lived Conn · No Public IP'}</text>
      </g>

      <g transform="translate(28, 174)">
        <rect width="194" height="110" rx="8" className="dg-node dg-node-green" />
        <text x="11" y="20" className="dg-n-title">Meta Muse (Cloud VM)</text>
        <text x="11" y="38" className="dg-n-sub">Muse Custom Connector</text>
        <text x="11" y="54" className="dg-n-sub">(Remote MCP Client)</text>
        <text x="11" y="74" className="dg-n-sub">{zh ? '经随包 cloudflared HTTPS 隧道' : 'Via Bundled cloudflared HTTPS'}</text>
        <text x="11" y="94" className="dg-n-tag">Bearer / OAuth 2.1 PKCE</text>
      </g>

      {/* Col 2: Isolated Adapter Workers */}
      <rect x="266" y="16" width="258" height="282" rx="12" className="dg-zone dg-zone-indigo" />
      <text x="278" y="36" className="dg-zone-lbl">{zh ? '独立隔离的 Adapter 子进程' : 'ISOLATED ADAPTER WORKERS'}</text>

      <g transform="translate(278, 48)">
        <rect width="234" height="110" rx="8" className="dg-node dg-node-primary" />
        <text x="11" y="20" className="dg-n-title">ImChatRuntime {zh ? '公共引擎' : 'Engine'}</text>
        <text x="11" y="38" className="dg-n-sub">{zh ? '• 默认拒绝 + 6 位一次性配对门禁' : '• Default-deny + 6-digit pairing'}</text>
        <text x="11" y="54" className="dg-n-sub">{zh ? '• 消息幂等去重与串行队列' : '• Message dedup & serial queue'}</text>
        <text x="11" y="70" className="dg-n-sub">{zh ? '• 流式卡片节流 + 安全附件边界' : '• Stream throttle & safe uploads'}</text>
        <text x="11" y="86" className="dg-n-sub">{zh ? '• 桌面 / 网页 / IM 三端审批同步' : '• 3-way approval sync'}</text>
      </g>

      <g transform="translate(278, 174)">
        <rect width="234" height="110" rx="8" className="dg-node dg-node-green" />
        <text x="11" y="20" className="dg-n-title">IM Worker: muse (:17464)</text>
        <text x="11" y="38" className="dg-n-sub">Streamable HTTP MCP (/mcp)</text>
        <text x="11" y="54" className="dg-n-sub">{zh ? '• 独立回环监听，不暴露主端口' : '• Loopback only, isolated port'}</text>
        <text x="11" y="70" className="dg-n-sub">{zh ? '• 受控目录白名单 + 调用审计' : '• Root allowlist + audit log'}</text>
        <text x="11" y="86" className="dg-n-sub">{zh ? '• 15s 心跳上报 + 崩溃隔离' : '• 15s heartbeat + crash isolation'}</text>
      </g>

      {/* Col 3: Supervisor + Core + Desktop UI */}
      <rect x="556" y="16" width="248" height="282" rx="12" className="dg-zone dg-zone-neutral" />
      <text x="568" y="36" className="dg-zone-lbl">{zh ? '监督控制面与会话核心' : 'SUPERVISOR & RUNTIME CORE'}</text>

      <g transform="translate(568, 48)">
        <rect width="224" height="68" rx="8" className="dg-node" />
        <text x="11" y="20" className="dg-n-title">ImAdapterSupervisor</text>
        <text x="11" y="37" className="dg-n-sub">{zh ? 'mutark-runtime --im-adapter 自举' : 'Self-bootstrapped worker spawn'}</text>
        <text x="11" y="53" className="dg-n-sub">{zh ? '指数退避自愈 · 配置热重启' : 'Backoff restart · Hot reload'}</text>
      </g>

      <g transform="translate(568, 130)">
        <rect width="224" height="68" rx="8" className="dg-node dg-node-primary" />
        <text x="11" y="20" className="dg-n-title">{zh ? 'Mutark 会话核心' : 'Mutark Session Core'}</text>
        <text x="11" y="37" className="dg-n-sub">REST: /api/sessions · /providers</text>
        <text x="11" y="53" className="dg-n-sub">WS: /ws/:id ({zh ? '断线补帧' : 'replay'})</text>
      </g>

      <g transform="translate(568, 212)">
        <rect width="224" height="72" rx="8" className="dg-node dg-node-amber" />
        <text x="11" y="20" className="dg-n-title">{zh ? '桌面设置 → IM 接入' : 'Desktop Settings → IM'}</text>
        <text x="11" y="37" className="dg-n-sub">{zh ? '扫码建机器人 · 配对码审批' : 'QR Setup · Pairing Approval'}</text>
        <text x="11" y="53" className="dg-n-sub">{zh ? '仅限本地桌面读写加密配置' : 'Desktop-only encrypted config'}</text>
      </g>

      {/* Arrows */}
      <line x1="222" y1="100" x2="274" y2="100" className="dg-line-acc" markerEnd="url(#im-arr-acc)" markerStart="url(#im-arr-acc)" />
      <line x1="222" y1="228" x2="274" y2="228" className="dg-line-grn" markerEnd="url(#im-arr-grn)" markerStart="url(#im-arr-grn)" />
      <line x1="512" y1="84" x2="564" y2="84" className="dg-line" markerEnd="url(#im-arr)" markerStart="url(#im-arr)" />
      <line x1="512" y1="142" x2="564" y2="160" className="dg-line-acc" markerEnd="url(#im-arr-acc)" markerStart="url(#im-arr-acc)" />
      <line x1="512" y1="212" x2="564" y2="178" className="dg-line-grn" markerEnd="url(#im-arr-grn)" markerStart="url(#im-arr-grn)" />
      <line x1="680" y1="116" x2="680" y2="128" className="dg-line-dash" />
      <line x1="680" y1="198" x2="680" y2="210" className="dg-line" markerEnd="url(#im-arr)" markerStart="url(#im-arr)" />
    </svg>
  )
}

export function ArchDiagram({ id, lang }: ArchDiagramProps) {
  const zh = lang === 'zh'
  switch (id) {
    case 'system-overview':
      return <SystemOverviewSvg zh={zh} />
    case 'agent-loop':
      return <AgentLoopSvg zh={zh} />
    case 'terminal-cli':
      return <TerminalCliSvg zh={zh} />
    case 'mobile-connect':
      return <MobileConnectSvg zh={zh} />
    case 'im-muse':
      return <ImMuseSvg zh={zh} />
  }
}
