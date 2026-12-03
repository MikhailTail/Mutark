import { describe, test, expect } from 'bun:test'
import { decidePermission, type ToolDescriptor } from '../src/runtime/permissions/mode.ts'

const read: ToolDescriptor = { name: 'Read', isReadOnly: true, category: 'read' }
const write: ToolDescriptor = { name: 'Write', isReadOnly: false, category: 'write' }
const shell: ToolDescriptor = { name: 'Bash', isReadOnly: false, category: 'shell' }

describe('permission modes（照搬 cc-haha 语义）', () => {
  test('只读工具任何模式都放行', () => {
    for (const m of ['default', 'plan', 'acceptEdits', 'bypassPermissions', 'dontAsk'] as const) {
      expect(decidePermission(m, read).kind).toBe('allow')
    }
  })

  test('bypassPermissions 全部放行', () => {
    expect(decidePermission('bypassPermissions', write).kind).toBe('allow')
    expect(decidePermission('bypassPermissions', shell).kind).toBe('allow')
  })

  test('dontAsk 拒绝写/执行', () => {
    expect(decidePermission('dontAsk', write).kind).toBe('deny')
    expect(decidePermission('dontAsk', shell).kind).toBe('deny')
  })

  test('acceptEdits 自动接受写文件，shell 仍需确认', () => {
    expect(decidePermission('acceptEdits', write).kind).toBe('allow')
    expect(decidePermission('acceptEdits', shell).kind).toBe('ask')
  })

  test('default / plan 写和 shell 都需确认', () => {
    for (const m of ['default', 'plan'] as const) {
      expect(decidePermission(m, write).kind).toBe('ask')
      expect(decidePermission(m, shell).kind).toBe('ask')
    }
  })
})
