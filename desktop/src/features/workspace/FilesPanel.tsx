/** 文件面板 —— 工作区文件树 */
import { useEffect, useState } from 'react'
import { fetchTree, type TreeNode } from '../../api/client'
import { FileTree } from './FileTree'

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

  useEffect(() => {
    if (!sessionId) return
    fetchTree(baseUrl, sessionId, '.', 3).then(setTree).catch(e => setError(e.message))
  }, [baseUrl, sessionId])

  if (!sessionId) return <div className="empty">连接后查看工作区文件</div>

  return (
    <div className="files-panel">
      {error ? (
        <div className="preview-error">{error}</div>
      ) : (
        <div className="files-tree-scroll">
          <FileTree tree={tree} onOpen={onOpenFile} />
        </div>
      )}
    </div>
  )
}
