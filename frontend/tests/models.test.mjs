import test from 'node:test'
import assert from 'node:assert/strict'
import { resolveSelection, restoreSelection } from '../src/stores/models.ts'

const catalog = { default_model: 'a', models: [
  { id: 'a', reasoning_levels: ['off', 'high'], default_effort: 'high' },
  { id: 'b', reasoning_levels: ['low'], default_effort: 'low' },
  { id: 'c', reasoning_levels: [], default_effort: null },
] }

test('切换模型时使用目标模型档位，不支持思考时清空', () => {
  assert.equal(resolveSelection(catalog, 'b', 'high').reasoning_effort, 'low')
  assert.equal(resolveSelection(catalog, 'c', 'high').reasoning_effort, null)
  assert.equal(resolveSelection(catalog, 'deleted').model, 'a')
})

test('草稿、会话记录、最近选择和默认值按优先级恢复', () => {
  const last = JSON.stringify({ model: 'b' })
  const history = [{ type: 'agent_start', payload: { model: 'a', reasoning_effort: 'off' } },
    { type: 'subagent_start', payload: { model: 'c' } }]
  assert.equal(restoreSelection(catalog, history, '{"model":"c"}', last).model, 'c')
  assert.equal(restoreSelection(catalog, history, null, last).reasoning_effort, 'off')
  assert.equal(restoreSelection(catalog, [], null, last).model, 'b')
  assert.equal(restoreSelection(catalog, [], '{', null).model, 'a')
})
