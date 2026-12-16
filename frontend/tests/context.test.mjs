import test from 'node:test'
import assert from 'node:assert/strict'
import { readUsage, usageView } from '../src/stores/context.ts'

const usage = { model: 'a', used_tokens: 192000, context_window: 256000, estimated: true,
  breakdown: { history: 190000, current_task: 2000 } }

test('用量按模型展示，缺失字段和无效窗口不产生错误比例', () => {
  const view = usageView(readUsage(usage), 'a')
  assert.equal(view.percent, '75.0%')
  assert.equal(view.extended, false)
  assert.equal(view.rows.reduce((sum, row) => sum + row.tokens, 0), 192000)
  assert.equal(usageView(readUsage(usage), 'b'), undefined)
  assert.equal(readUsage({ ...usage, context_window: 0 }), undefined)
  assert.equal(readUsage({}), undefined)
})

test('超出软窗口时圆环填满，文字显示实际比例', () => {
  const view = usageView(readUsage({ ...usage, used_tokens: 320000 }), 'a')
  assert.equal(view.percent, '125.0%')
  assert.equal(view.extended, true)
  assert.equal(view.fill, 100)
})
