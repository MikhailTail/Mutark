/**
 * 设置 → 关于（AboutTab）
 *
 * 集中展示 Mutark 版本、作者、开源协议、官方技术文档直达入口与 GitHub 仓库。
 * 在 Electron 环境下通过 window.mutarkHost.openExternal 在系统默认浏览器中打开外部链接。
 */

import { useState } from 'react'

const DOCS_BASE = 'https://mmluulmm.com/mutark/docs'
const GITHUB_REPO = 'https://github.com/MikhailTail/Mutark'
const GITHUB_AUTHOR = 'https://github.com/MikhailTail'
const AUTHOR_HOME = 'https://mmluulmm.com'

const QUICK_DOC_LINKS: Array<{ label: string; desc: string; url: string }> = [
  { label: '文档主页 · 选择您的 Mutark', desc: '桌面端、CLI、手机网页与 IM 全景概览', url: `${DOCS_BASE}/` },
  { label: '快速入门与模型配置', desc: '三步上手与多模型预设（需自备 API Key）', url: `${DOCS_BASE}/getting-started/` },
  { label: 'Subagents 与 Swarm 蜂巢', desc: '并行子代理、worktree 隔离与蜂巢关系图', url: `${DOCS_BASE}/swarm/` },
  { label: 'PTY 终端与 mutark / mtk CLI', desc: '双停靠终端、管道审查与 PATH 配置', url: `${DOCS_BASE}/cli-terminal/` },
  { label: '手机网页远程连接与 IM', desc: '免装 App 扫码直连、Cloudflare 隧道与 IM 适配', url: `${DOCS_BASE}/mobile/` },
  { label: '安全与细粒度权限规则', desc: 'allow/ask/deny 规则、敏感路径保护与边界说明', url: `${DOCS_BASE}/security/` },
]

function openExternalUrl(url: string) {
  if (window.mutarkHost?.openExternal) {
    void window.mutarkHost.openExternal(url)
    return
  }
  window.open(url, '_blank', 'noopener,noreferrer')
}

export function AboutTab() {
  const [copiedKey, setCopiedKey] = useState<string | null>(null)

  const copyText = async (key: string, value: string) => {
    try {
      await navigator.clipboard.writeText(value)
      setCopiedKey(key)
      window.setTimeout(() => setCopiedKey(prev => (prev === key ? null : prev)), 1800)
    } catch {
      /* ignore */
    }
  }

  return (
    <section className="settings-section about-section">
      {/* 品牌与版本头卡 */}
      <div className="about-hero-card">
        <img className="about-logo" src="./icon-256.png" alt="Mutark" />
        <div className="about-hero-body">
          <div className="about-title-row">
            <h3>Mutark</h3>
            <span className="about-badge">v0.1.0</span>
            <span className="about-badge muted">MIT License</span>
          </div>
          <p className="about-tagline">
            自研桌面端 AI Agent 工作台（Desktop + CLI + 手机网页远程 + IM），聚焦多 Agent / Swarm 可视化协作与全栈本地工具链。
          </p>
          <p className="about-subnote">
            注：Mutark 仅作为本地客户端与运行工具，需自备对应模型服务商的 API Key，软件本身不提供大模型服务。
          </p>
        </div>
      </div>

      {/* 官方技术文档 */}
      <div className="about-card">
        <div className="about-card-head">
          <div>
            <h4>技术文档</h4>
            <p className="provider-desc">在线中英双语技术文档，包含交互式概览、CLI 速查、权限治理与排错指南。</p>
          </div>
          <div className="about-actions">
            <button
              type="button"
              className="settings-btn sm"
              onClick={() => void copyText('docs', `${DOCS_BASE}/`)}
            >
              {copiedKey === 'docs' ? '✓ 已复制' : '复制网址'}
            </button>
            <button
              type="button"
              className="settings-btn primary sm"
              onClick={() => openExternalUrl(`${DOCS_BASE}/`)}
            >
              打开技术文档 ↗
            </button>
          </div>
        </div>
        <div className="about-url-line">
          <code>{DOCS_BASE}/</code>
        </div>
        <div className="about-doc-grid">
          {QUICK_DOC_LINKS.map(item => (
            <button
              key={item.url}
              type="button"
              className="about-doc-item"
              onClick={() => openExternalUrl(item.url)}
            >
              <span className="about-doc-title">
                {item.label} <span aria-hidden="true">↗</span>
              </span>
              <span className="about-doc-desc">{item.desc}</span>
            </button>
          ))}
        </div>
      </div>

      {/* GitHub 开源仓库与作者 */}
      <div className="about-grid-two">
        <div className="about-card">
          <div className="about-card-head">
            <div>
              <h4>GitHub 项目</h4>
              <p className="provider-desc">源码仓库、版本发布与问题反馈。</p>
            </div>
          </div>
          <div className="about-url-line">
            <code>github.com/MikhailTail/Mutark</code>
          </div>
          <div className="about-actions wrap">
            <button
              type="button"
              className="settings-btn primary sm"
              onClick={() => openExternalUrl(GITHUB_REPO)}
            >
              GitHub 仓库 ↗
            </button>
            <button
              type="button"
              className="settings-btn sm"
              onClick={() => openExternalUrl(`${GITHUB_REPO}/releases`)}
            >
              版本发布 ↗
            </button>
            <button
              type="button"
              className="settings-btn sm"
              onClick={() => openExternalUrl(`${GITHUB_REPO}/issues`)}
            >
              问题反馈 ↗
            </button>
            <button
              type="button"
              className="settings-btn sm"
              onClick={() => void copyText('repo', GITHUB_REPO)}
            >
              {copiedKey === 'repo' ? '✓ 已复制' : '复制地址'}
            </button>
          </div>
        </div>

        <div className="about-card">
          <div className="about-card-head">
            <div>
              <h4>作者与版权</h4>
              <p className="provider-desc">独立开发维护 · MIT 开源协议。</p>
            </div>
          </div>
          <dl className="about-meta-list">
            <div>
              <dt>作者</dt>
              <dd><strong>MikhailTail</strong></dd>
            </div>
            <div>
              <dt>个人主页</dt>
              <dd><code>mmluulmm.com</code></dd>
            </div>
            <div>
              <dt>技术栈</dt>
              <dd>Electron 42 · Bun · React 19 · TypeScript</dd>
            </div>
          </dl>
          <div className="about-actions wrap">
            <button
              type="button"
              className="settings-btn sm"
              onClick={() => openExternalUrl(AUTHOR_HOME)}
            >
              访问作者主页 ↗
            </button>
            <button
              type="button"
              className="settings-btn sm"
              onClick={() => openExternalUrl(GITHUB_AUTHOR)}
            >
              GitHub 主页 ↗
            </button>
          </div>
        </div>
      </div>

      <div className="about-foot">
        Copyright © 2026 MikhailTail · Released under the MIT License
      </div>
    </section>
  )
}
