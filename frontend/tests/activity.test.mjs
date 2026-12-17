import test from 'node:test'
import assert from 'node:assert/strict'
import { foldPart, finishParts } from '../src/stores/activity.ts'

function timeline() {
  const parts = []
  let seq = 0
  function push(type, payload) {
    foldPart(parts, { type, seq: ++seq, ts: seq, agent: 'assistant', payload })
  }
  return { parts, push }
}

test('工具参数按编号配对并保留前后文本', () => {
  const { parts, push } = timeline()
  push('text_delta', { content: '先核算' })
  push('tool_call', { name: 'calculate', call_id: 'a', arguments: { expression: '1/0' } })
  push('tool_call', { name: 'load_skill', call_id: 'b', arguments: { name: 'code-review' }, version: '2' })
  push('tool_result', { call_id: 'b', output: '已加载' })
  push('tool_result', { call_id: 'a', output: '除零', failed: true })
  push('text_delta', { content: '结果' })
  assert.deepEqual(parts.map(p => p.kind), ['text', 'group', 'text'])
  const [tool, skill] = parts[1].items
  assert.equal(tool.status, 'error')
  assert.equal(tool.output, '除零')
  assert.equal(skill.name, 'code-review')
  assert.equal(skill.version, '2')
  assert.equal(skill.status, 'completed')
})

test('两个相同角色的并行任务各自维护工具、输出和状态', () => {
  const { parts, push } = timeline()
  for (const id of ['a', 'b']) {
    push('tool_call', { name: 'spawn_agent', call_id: id, arguments: { role: 'worker', task: id } })
    push('tool_result', { name: 'spawn_agent', call_id: id, output: JSON.stringify({
      role: 'worker', agent_id: id, run_id: id, status: 'started',
    }) })
    push('subagent_tool_call', { agent_id: id, run_id: id, name: 'read_file', call_id: 'x' })
  }
  const [a, b] = parts[0].items
  push('subagent_tool_result', { agent_id: 'b', run_id: 'b', output: '材料', call_id: 'x' })
  push('subagent_text_delta', { agent_id: 'b', run_id: 'b', content: '正文' })
  push('subagent_end', { agent_id: 'b', run_id: 'b', status: 'completed' })
  push('tool_call', { name: 'wait_agent', call_id: 'c' })
  push('tool_result', { name: 'wait_agent', call_id: 'c', output: '{"agent_id":"b","answer":"正文","status":"completed"}' })
  assert.equal(parts[0].items.length, 2)
  assert.equal(b.output, '正文')
  assert.equal(b.children[0].output, '材料')
  assert.equal(a.status, 'running')
  finishParts(parts, 100)
  assert.equal(a.status, 'interrupted')
  assert.equal(a.children[0].status, 'interrupted')
  assert.equal(b.status, 'completed')
})

test('子任务错误与已输出的文本分离，收取结果后仍保留原因', () => {
  const { parts, push } = timeline()
  const ids = { agent_id: 'a', run_id: 'r' }
  push('tool_call', { name: 'spawn_agent', call_id: 'x', arguments: { role: 'worker' } })
  push('tool_result', { name: 'spawn_agent', call_id: 'x', output: JSON.stringify({ ...ids, status: 'started' }) })
  push('subagent_text_delta', { ...ids, content: '已读文件' })
  const failure = { ...ids, status: 'error', message: '模型输出达到长度上限' }
  push('subagent_end', failure)
  push('tool_result', { name: 'wait_agent', call_id: 'y', output: JSON.stringify(failure) })
  const item = parts[0].items[0]
  assert.equal(item.status, 'error')
  assert.equal(item.output, '已读文件')
  assert.equal(item.error, failure.message)
})

test('手动技能和旧版委派历史都能回放', () => {
  const { parts, push } = timeline()
  push('skill_start', { name: 'text-summary', version: '1.0' })
  push('skill_end', { name: 'text-summary' })
  push('tool_call', { name: 'spawn_agent', call_id: 'a', arguments: { role: 'explorer' } })
  push('tool_result', { name: 'spawn_agent', call_id: 'a', output: '{"agent_id":"old","status":"started"}' })
  push('tool_result', { name: 'wait_agent', call_id: 'b', output: '{"agent_id":"old","status":"completed","answer":"原结果"}' })
  assert.equal(parts[0].items[0].status, 'completed')
  assert.equal(parts[0].items[1].output, '原结果')
})

test('中断补齐的工具结果标记为已中断并保留已完成工具', () => {
  const { parts, push } = timeline()
  push('tool_call', { name: 'read_file', call_id: 'a', arguments: { path: 'a.txt' } })
  push('tool_call', { name: 'search_file', call_id: 'b', arguments: { query: 'x' } })
  push('tool_result', { call_id: 'a', name: 'read_file', output: '已完成', failed: false })
  push('tool_result', {
    call_id: 'b', name: 'search_file', output: '本轮已中断，未取得工具结果。', failed: true, status: 'interrupted',
  })
  const [first, second] = parts[0].items
  assert.equal(first.status, 'completed')
  assert.equal(first.output, '已完成')
  assert.equal(second.status, 'interrupted')
  assert.equal(second.output, '本轮已中断，未取得工具结果。')
})

test('同批工具分别标注待执行、开始、完成和引导后跳过', () => {
  const { parts, push } = timeline()
  for (const id of ['a', 'b']) push('tool_call', { name: 'read_file', call_id: id, operation_id: id })
  const [first, second] = parts[0].items
  assert.equal(first.status, 'pending')
  push('operation_start', { operation_id: 'a' })
  assert.equal(first.status, 'running')
  assert.equal(second.status, 'pending')
  push('tool_result', { call_id: 'a', output: '文件内容' })
  push('tool_result', { call_id: 'b', status: 'skipped' })
  assert.equal(first.status, 'completed')
  assert.equal(second.status, 'skipped')
})
