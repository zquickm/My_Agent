import test from 'node:test'
import assert from 'node:assert/strict'
import { readUsage, usageView } from '../src/stores/context.ts'

const usage = { model: 'a', used_tokens: 192000, context_window: 256000, estimated: true,
  breakdown: { history: 190000, current_task: 2000 } }

test('用量按模型展示，缺失字段和无效窗口不产生错误比例', () => {
  const view = usageView(readUsage(usage), 'a')
  assert.equal(view.percent, '75.0%')
  assert.equal(view.extended, false)
  assert.deepEqual(view.rows.map(row => row.percent), ['0.0%', '0.0%', '0.0%', '99.0%', '0.0%', '1.0%'])
  assert.equal(view.cachePercent, undefined)
  assert.equal(usageView(readUsage(usage), 'b'), undefined)
  assert.equal(readUsage({ ...usage, context_window: 0 }), undefined)
  assert.equal(readUsage({}), undefined)
})

test('分类占比按当前用量计算，保留一位小数后总和仍为百分之百', () => {
  const view = usageView(readUsage({ ...usage, used_tokens: 3, breakdown: { system: 1, tools: 1, history: 1 } }), 'a')
  assert.equal(view.rows.reduce((sum, row) => sum + Math.round(parseFloat(row.percent) * 10), 0), 1000)
  const empty = usageView(readUsage({ ...usage, used_tokens: 0, breakdown: {} }), 'a')
  assert.ok(empty.rows.every(row => row.percent === '0.0%'))
})

test('命中率仅按实际输入计算，零命中与缺少数据可区分', () => {
  const snapshot = { ...usage, estimated: false, prompt_tokens: 160000 }
  const rate = hit => usageView(readUsage({ ...snapshot, cache_hit_tokens: hit }), 'a').cachePercent
  assert.equal(rate(148000), '92.5%')
  assert.equal(rate(0), '0.0%')
  assert.equal(rate(160000), '100.0%')
  for (const invalid of [undefined, null, -1, 160001, '12']) assert.equal(rate(invalid), undefined)
  assert.equal(usageView(readUsage({ ...snapshot, estimated: true, cache_hit_tokens: 50 }), 'a').cachePercent, undefined)
})

test('超出软窗口时圆环填满，文字显示实际比例', () => {
  const view = usageView(readUsage({ ...usage, used_tokens: 320000 }), 'a')
  assert.equal(view.percent, '125.0%')
  assert.equal(view.extended, true)
  assert.equal(view.fill, 100)
})

test('有记忆用量时独立展示，旧会话不增加空行', () => {
  const view = usageView({ ...usage, used_tokens: 100, breakdown: { memory: 20, skills: 80 } }, 'a')
  assert.equal(view.rows.find(row => row.label === '项目与会话记忆').percent, '20.0%')
  assert.equal(usageView(usage, 'a').rows.some(row => row.label === '项目与会话记忆'), false)
})
