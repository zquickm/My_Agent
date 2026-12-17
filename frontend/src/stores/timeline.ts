import type { ChatEvent } from '../api/chat'

// 每次打开会话先接收实时事件，等历史返回后按序合并。临时角色的事件序号允许有间隔。
export class Timeline {
  receivedSeq = 0
  renderedSeq = 0
  loading = true
  private pending = new Map<number, ChatEvent>()

  receive(event: ChatEvent) {
    if (event.seq <= this.renderedSeq) return
    this.receivedSeq = Math.max(this.receivedSeq, event.seq)
    this.pending.set(event.seq, event)
  }

  hydrate(history: ChatEvent[]) {
    for (const event of history) this.receive(event)
    this.loading = false
  }

  render(limit: number | null, fold: (event: ChatEvent) => void) {
    if (this.loading || limit === this.renderedSeq) return
    for (const seq of [...this.pending.keys()].sort((a, b) => a - b)) {
      if (limit !== null && seq > limit) break
      fold(this.pending.get(seq)!)
      this.pending.delete(seq)
      this.renderedSeq = seq
    }
  }
}
