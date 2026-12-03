/** 预览面板 —— 有选中文件则显示文件预览，否则提示 */
import { FilePreview } from './FilePreview'

export function PreviewPanel({
  baseUrl,
  sessionId,
  path,
  rootDir,
  onOpenFile,
}: {
  baseUrl: string
  sessionId: string | null
  path: string | null
  /** 会话工作目录（用于显示完整路径） */
  rootDir?: string
  /** 点击预览内文档链接时，在当前面板打开对应文件 */
  onOpenFile?: (path: string) => void
}) {
  if (!sessionId) return <div className="empty">连接后预览文件</div>
  if (!path) return <div className="empty">在「文件」标签中选择文件以预览</div>
  return (
    <div className="preview-panel">
      <FilePreview baseUrl={baseUrl} sessionId={sessionId} path={path} rootDir={rootDir} onOpenFile={onOpenFile} />
    </div>
  )
}
