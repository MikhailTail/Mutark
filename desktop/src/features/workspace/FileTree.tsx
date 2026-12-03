/** 工作区文件树 —— 展开目录、点击文件触发预览 */
import { useState } from 'react'
import type { TreeNode } from '../../api/client'
import { FileIcon, IconFolder, IconChevron } from '../../components/icons'

function extOf(name: string): string {
  return name.split('.').pop()?.toLowerCase() ?? ''
}

function TreeItem({
  node,
  depth,
  onOpen,
}: {
  node: TreeNode
  depth: number
  onOpen: (path: string) => void
}) {
  const [open, setOpen] = useState(depth === 0)
  const pad = 8 + depth * 14

  if (node.type === 'dir') {
    return (
      <div>
        <button className="ft-row ft-dir" style={{ paddingLeft: pad }} onClick={() => setOpen(v => !v)}>
          <span className="ft-chevron">
            <IconChevron size={12} open={open} />
          </span>
          <span className="ft-folder-icon">
            <IconFolder size={14} filled />
          </span>
          <span className="ft-name">{node.name}</span>
        </button>
        {open &&
          node.children?.map(c => <TreeItem key={c.path} node={c} depth={depth + 1} onOpen={onOpen} />)}
      </div>
    )
  }
  return (
    <button className="ft-row ft-file" style={{ paddingLeft: pad }} onClick={() => onOpen(node.path)} title={node.path}>
      {/* 与目录行的 chevron 对齐留白 */}
      <span className="ft-chevron" />
      <span className="ft-icon">
        <FileIcon ext={extOf(node.name)} size={14} />
      </span>
      <span className="ft-name">{node.name}</span>
    </button>
  )
}

export function FileTree({ tree, onOpen }: { tree: TreeNode[]; onOpen: (path: string) => void }) {
  if (tree.length === 0) return <div className="empty">空目录</div>
  return (
    <div className="file-tree">
      {tree.map(n => (
        <TreeItem key={n.path} node={n} depth={0} onOpen={onOpen} />
      ))}
    </div>
  )
}
