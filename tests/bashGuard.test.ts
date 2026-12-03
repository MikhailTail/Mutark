import { describe, test, expect } from 'bun:test'
import { detectCwdEscape } from '../src/runtime/tools/builtin.ts'

const cwd = process.platform === 'win32' ? 'C:\\work\\proj' : '/work/proj'

describe('Bash cwd 越界检测', () => {
  test('工作目录内命令放行', () => {
    expect(detectCwdEscape('ls -la', cwd)).toBeNull()
    expect(detectCwdEscape('cd sub && ls', cwd)).toBeNull()
    expect(detectCwdEscape('echo hi > out.txt', cwd)).toBeNull()
  })

  test('引号内的 cd 不算命令（不误伤）', () => {
    expect(detectCwdEscape('git commit -m "fix cd .. handling"', cwd)).toBeNull()
    expect(detectCwdEscape('rg "cd \\.\\." src', cwd)).toBeNull()
  })

  test('cd 到上级/根/家目录被拦', () => {
    expect(detectCwdEscape('cd ..', cwd)).not.toBeNull()
    expect(detectCwdEscape('cd ../..', cwd)).not.toBeNull()
    expect(detectCwdEscape('cd ~', cwd)).not.toBeNull()
    expect(detectCwdEscape('ls && cd .. && rm -rf x', cwd)).not.toBeNull()
  })

  test('cd 到绝对路径之外被拦', () => {
    const outside = process.platform === 'win32' ? 'C:\\Windows' : '/etc'
    expect(detectCwdEscape(`cd "${outside}"`, cwd)).not.toBeNull()
  })
})
