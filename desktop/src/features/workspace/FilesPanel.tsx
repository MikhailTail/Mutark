/** 文件面板 —— 文件树 + 内置浏览器入口 */
import { useEffect, useState } from 'react'
import { fetchTree, type TreeNode } from '../../api/client'
import { FileTree } from './FileTree'
import { BrowserPreview } from './BrowserPreview'

export function FilesPanel({
  baseUrl,
  sessionId,
  onOpenFile,
}: {
  baseUrl: string
  sessionId: string | null
  onOpenFile: (path: string) => void
}) {
  const [tree, setTree] = useState<TreeNode[]>([])
  const [error, setError] = useState<string | null>(null)
  const [showBrowser, setShowBrowser] = useState(false)

  useEffect(() => {
    if (!sessionId) return
    fetchTree(baseUrl, sessionId, '.', 3).then(setTree).catch(e => setError(e.message))
  }, [baseUrl, sessionId])

  if (!sessionId) return <div className="empty">连接后查看工作区文件</div>

  return (
    <div className="files-panel">
      <div className="files-bar">
        <button className={`files-tab ${!showBrowser ? 'active' : ''}`} onClick={() => setShowBrowser(false)}>
          文件树
        </button>
        <button className={`files-tab ${showBrowser ? 'active' : ''}`} onClick={() => setShowBrowser(true)}>
          浏览器
        </button>
      </div>
      {showBrowser ? (
        <BrowserPreview />
      ) : error ? (
        <div className="preview-error">{error}</div>
      ) : (
        <div className="files-tree-scroll">
          <FileTree tree={tree} onOpen={onOpenFile} />
        </div>
      )}
    </div>
  )
}
