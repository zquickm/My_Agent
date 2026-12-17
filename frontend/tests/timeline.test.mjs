import test from 'node:test'
import assert from 'node:assert/strict'
import { Timeline } from '../src/stores/timeline.ts'

test('历史重放合并实时事件，暂停后只接收，恢复按序且不重复', () => {
  const timeline = new Timeline()
  const shown = []
  const render = limit => timeline.render(limit, event => shown.push(event.seq))
  timeline.receive({ seq: 4 })
  render(null)
  assert.deepEqual(shown, [])
  timeline.hydrate([{ seq: 1 }, { seq: 2 }, { seq: 4 }])
  render(2)
  timeline.receive({ seq: 5 })
  render(2)
  assert.equal(timeline.receivedSeq, 5)
  assert.equal(timeline.renderedSeq, 2)
  assert.deepEqual(shown, [1, 2])
  render(null)
  timeline.receive({ seq: 4 })
  render(null)
  assert.deepEqual(shown, [1, 2, 4, 5])
})
