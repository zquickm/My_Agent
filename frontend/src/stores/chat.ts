import { readUsage, type ContextUsage } from './context'
import { computed, ref, reactive, onScopeDispose } from 'vue'
import { Timeline } from './timeline'
import { resolveSelection, restoreSelection, type Selection } from './models'
import { fetchModels, type ModelCatalog } from '../api/chat'
import { defineStore } from 'pinia'
import { finishParts, foldPart, type Part } from './activity'
import {
  createSession, deleteSession, fetchProjects, fetchSessions, interruptAgent,
  loadHistory, pickProject, setSessionPinned, submitRun, rewriteTurn, controlRun, type Control, type RunState,
  type ChatEvent, type ProjectInfo, type SessionInfo,
} from '../api/chat'

export interface ChatNode {
  seq: number
  role: 'user' | 'assistant'
  text: string
  skill?: string
  done: boolean
  parts: Part[]
  lastSeq: number
  lastTime: number
  failed?: boolean
  interrupted?: boolean
}

export const useChatStore = defineStore('chat', () => {
  const contextUsage = ref<ContextUsage>()
  const nodes = ref<ChatNode[]>([])
  const busy = ref(false)
  const states = reactive(new Map<string, RunState>())
  const drafts = reactive(new Map<string, { text: string; skill?: string }>())
  const unread = reactive(new Set<string>())
  const pendingPause = reactive(new Map<string, number | null>())
  const commands = new Map<string, Promise<void>>()
  const stoppingIds = reactive(new Set<string>())
  let timeline = new Timeline()
  let source: EventSource | undefined
  const disconnected = ref(false)
  onScopeDispose(() => source?.close())
  const error = ref('')
  const sessionId = ref(localStorage.getItem('my_agent_session') ?? '')
  const current = computed(() => states.get(sessionId.value))
  const activeRunId = computed(() => current.value?.run_id)
  const stopping = computed(() => stoppingIds.has(sessionId.value))
  const draft = computed(() => {
    const id = sessionId.value
    if (!drafts.has(id)) drafts.set(id, { text: '' })
    return drafts.get(id)!
  })
  const paused = computed(() => pendingPause.has(sessionId.value)
    ? pendingPause.get(sessionId.value) !== null
    : current.value?.status === 'pausing' || current.value?.status === 'paused')

  function render() {
    const id = sessionId.value
    const limit = pendingPause.has(id) ? pendingPause.get(id) : current.value?.freeze_seq
    timeline.render(limit ?? null, fold)
  }

  function update(id: string, state: RunState) {
    const previous = states.get(id)
    if (previous && state.revision <= previous.revision) return
    states.set(id, state)
    if (previous?.run_id && previous.run_id !== state.run_id) {
      stoppingIds.delete(id)
      if (id !== sessionId.value) unread.add(id)
      void refreshSessions()
    }
    if (sessionId.value === id) {
      if (state.problem) error.value = state.problem
      render()
    }
  }

  let listVersion = 0
  async function refreshSessions() {
    const version = ++listVersion
    const all = await fetchSessions().catch(() => null)
    if (all && version === listVersion) sessions.value = all
  }

  function connect() {
    source?.close()
    source = new EventSource('/api/events')
    source.onerror = () => { disconnected.value = true }
    source.onmessage = ({ data }) => {
      const packet = JSON.parse(data)
      if (packet.snapshot) {
        disconnected.value = false
        states.clear()
        stoppingIds.clear()
        for (const [id, state] of Object.entries<RunState>(packet.snapshot)) states.set(id, state)
        // 每次连接先订阅再读取历史，补齐断开期间遗漏的事件。
        void refreshSessions()
        void replay(sessionId.value).catch(showError)
        return
      }
      const id = packet.session
      if (packet.rewritten) {
        // 回退后序号会复用，重新装载历史并合并期间到达的新事件。
        if (id === sessionId.value) void replay(id).catch(showError)
        void refreshSessions()
        return
      }
      if (packet.state) update(id, packet.state)
      if (packet.event) {
        if (packet.event.type === 'user_message') void refreshSessions()
        if (id === sessionId.value) {
          timeline.receive(packet.event)
          render()
        }
      }
    }
  }

  const projectId = ref(Number(localStorage.getItem('my_agent_project')) || 1)
  const sessions = ref<SessionInfo[]>([])
  const catalog = ref<ModelCatalog>({ default_model: '', models: [] })
  const choice = ref<Selection>({ model: '', reasoning_effort: null })
  const currentModel = computed(() => catalog.value.models.find(m => m.id === choice.value.model))
  const latest = 'my_agent_last_model'
  const draftKey = (id: string) => 'my_agent_model_' + id

  function restoreModel(id: string, history: ChatEvent[]) {
    choice.value = restoreSelection(catalog.value, history,
      id ? localStorage.getItem(draftKey(id)) : null, localStorage.getItem(latest))
  }

  function choose(model: string, effort?: string) {
    if (busy.value) return
    choice.value = resolveSelection(catalog.value, model, effort)
    const saved = JSON.stringify(choice.value)
    localStorage.setItem(latest, saved)
    if (sessionId.value) localStorage.setItem(draftKey(sessionId.value), saved)
  }

  const projects = ref<ProjectInfo[]>([])
  const expandedProjects = ref(new Set<number>())
  const expandedKey = 'my_agent_expanded_projects'
  const projectSessions = computed(() => {
    const groups: Record<number, SessionInfo[]> = {}
    for (const session of sessions.value) {
      const group = groups[session.project_id] ??= []
      group.push(session)
    }
    for (const group of Object.values(groups)) {
      group.sort((a, b) => Number(b.pinned) - Number(a.pinned) || b.updated - a.updated)
    }
    return groups
  })
  function finish(ts?: number) {
    const node = nodes.value.at(-1)
    if (node?.role !== 'assistant' || node.done) return
    finishParts(node.parts, ts ?? node.lastTime, node.failed)
    node.done = true
  }

  function fold(ev: ChatEvent) {
    switch (ev.type) {
      case 'context_usage':
        contextUsage.value = readUsage(ev.payload)
        break
      case 'user_message': {
        finish()
        const { content, skill, skill_command } = ev.payload
        const rawText = String(content ?? '')
        const text = typeof skill_command === 'string'
          ? rawText.slice(skill_command.length).trimStart()
          : rawText
        nodes.value.push({
          seq: ev.seq,
          role: 'user',
          parts: [], lastSeq: ev.seq, lastTime: ev.ts,
          text,
          skill: typeof skill === 'string' ? skill : undefined,
          done: true,
        })
        break
      }
      case 'agent_start':
        finish()
        nodes.value.push({ seq: ev.seq, role: 'assistant', text: '', done: false,
          parts: [], lastSeq: ev.seq, lastTime: ev.ts })
        break
      case 'agent_end': {
        const node = nodes.value.at(-1)
        if (node?.role === 'assistant' && !node.done && ev.payload.status === 'interrupted') {
          node.interrupted = true
        }
        finish(ev.ts)
        break
      }
      case 'done':
        finish(ev.ts)
        break
      case 'error': {
        error.value = String(ev.payload.message ?? '未知错误')
        const node = nodes.value.at(-1)
        if (node?.role === 'assistant' && !node.done) node.failed = true
        break
      }
      default: {
        const node = nodes.value.at(-1)
        if (!node || node.role !== 'assistant' || node.done) break
        node.lastSeq = ev.seq
        node.lastTime = ev.ts
        foldPart(node.parts, ev)
        break
      }
    }
  }

  function resetView() {
    contextUsage.value = undefined
    nodes.value = []
    error.value = ''
  }

  function showError(e: unknown) {
    error.value = e instanceof Error ? e.message : String(e)
  }

  async function perform(action: () => Promise<void>) {
    if (busy.value) return
    busy.value = true
    error.value = ''
    try {
      await action()
    } catch (e) {
      error.value = e instanceof Error ? e.message : String(e)
    } finally {
      busy.value = false
    }
  }

  function selectProject(id: number) {
    projectId.value = id
    localStorage.setItem('my_agent_project', String(id))
  }

  async function replay(id: string) {
    const target = timeline = new Timeline()
    const history = id ? await loadHistory(id) : []
    if (target !== timeline) return
    resetView()
    restoreModel(id, history)
    target.hydrate(history)
    render()
    if (!activeRunId.value && !paused.value) finish()
    if (current.value?.problem) error.value = current.value.problem
  }

  async function selectSession(id: string) {
    sessionId.value = id
    unread.delete(id)
    localStorage.setItem('my_agent_session', id)
    resetView()
    await replay(id)
  }

  function init() {
    return perform(async () => {
      const [allProjects, allSessions, models] = await Promise.all([fetchProjects(), fetchSessions(), fetchModels()])
      catalog.value = models
      projects.value = allProjects
      sessions.value = allSessions
      const session = allSessions.find(item => item.session_id === sessionId.value)
      const project = allProjects.find(item => item.id === projectId.value) ?? allProjects[0]
      selectProject(session?.project_id ?? project?.id ?? 1)
      restoreExpandedProjects()
      // 初次载入要先知道冻结位置，避免刷新时短暂显示暂停后的内容。
      sessionId.value = session?.session_id ?? ''
      localStorage.setItem('my_agent_session', sessionId.value)
      connect()
    })
  }

  function restoreExpandedProjects() {
    // 空数组表示用户主动收起了所有项目。
    let saved: unknown
    try {
      saved = JSON.parse(localStorage.getItem(expandedKey) ?? 'null')
    } catch {
      saved = null
    }
    const ids = Array.isArray(saved) ? saved : [projectId.value]
    expandedProjects.value = new Set(projects.value.map(p => p.id).filter(id => ids.includes(id)))
  }

  function toggleProject(id: number, expand = !expandedProjects.value.has(id)) {
    if (expand) expandedProjects.value.add(id)
    else expandedProjects.value.delete(id)
    localStorage.setItem(expandedKey, JSON.stringify([...expandedProjects.value]))
  }

  function addProject() {
    return perform(async () => {
      const project = await pickProject()
      if (!project) return
      if (!projects.value.some(item => item.id === project.id)) projects.value.push(project)
      toggleProject(project.id, true)
    })
  }

  function switchSession(session: SessionInfo) {
    return perform(async () => {
      if (session.session_id === sessionId.value) return
      await selectSession(session.session_id)
      selectProject(session.project_id)
    })
  }

  async function openNewSession(id = projectId.value) {
    const session = await createSession(id)
    listVersion++
    selectProject(id)
    toggleProject(id, true)
    if (sessionId.value === session.session_id) return
    if (!sessions.value.some(item => item.session_id === session.session_id)) {
      sessions.value.unshift(session)
    }
    await selectSession(session.session_id)
  }

  function newSession(id: number) {
    return perform(() => openNewSession(id))
  }

  function togglePinned(session: SessionInfo) {
    return perform(async () => {
      await setSessionPinned(session.session_id, !session.pinned)
      session.pinned = !session.pinned
    })
  }

  function removeSession(id: string) {
    return perform(async () => {
      await deleteSession(id)
      listVersion++
      drafts.delete(id)
      states.delete(id)
      unread.delete(id)
      localStorage.removeItem(draftKey(id))
      sessions.value = sessions.value.filter(item => item.session_id !== id)
      if (sessionId.value === id) await selectSession('')
    })
  }

  function send(content: string, skill?: string) {
    if (!content.trim() || busy.value) return
    const selection = choice.value
    const original = draft.value
    return perform(async () => {
      if (!sessionId.value) {
        await openNewSession()
        choice.value = selection
        localStorage.setItem(draftKey(sessionId.value), JSON.stringify(selection))
      }
      const id = sessionId.value
      const state = await submitRun(id, content, selection.model, selection.reasoning_effort, skill)
      update(id, state)
      original.text = ''
      original.skill = undefined
    })
  }

  const canRewrite = computed(() => !busy.value && !disconnected.value && !paused.value &&
    !activeRunId.value && !current.value?.queue.length)

  async function rewrite(user: ChatNode, content?: string) {
    const last = nodes.value.slice().reverse().find(node => node.role === 'user')
    if (!canRewrite.value || !last || user.role !== 'user' || !nodes.value.includes(user)) return
    const id = sessionId.value
    await perform(async () => {
      const state = await rewriteTurn(id, user.seq, last.lastTime, content)
      update(id, state)
    })
  }

  function control(action: Control, messageId?: string) {
    const id = sessionId.value
    const owner = current.value?.owner
    if (!owner) return
    const seq = timeline.renderedSeq
    const toggle = action === 'pause' || action === 'resume'
    if (toggle) {
      // 先切换本地展示，再按点击顺序提交指令，避免较晚返回的暂停覆盖恢复。
      pendingPause.set(id, action === 'pause' ? seq : null)
      render()
    }
    const previous = commands.get(id) ?? Promise.resolve()
    const job = previous.then(async () => {
      try {
        update(id, await controlRun(id, owner, action, seq, messageId))
      } catch (e) {
        if (sessionId.value === id) showError(e)
        if (toggle) connect()
      }
    }).finally(() => {
      if (commands.get(id) !== job) return
      commands.delete(id)
      pendingPause.delete(id)
      if (id === sessionId.value) render()
    })
    commands.set(id, job)
    return job
  }

  async function stop() {
    const id = sessionId.value
    const runId = activeRunId.value
    if (!runId || stopping.value) return
    stoppingIds.add(id)
    try {
      await interruptAgent(id, 'main', runId)
    } catch (e) {
      stoppingIds.delete(id)
      if (id === sessionId.value) showError(e)
    }
  }

  return {
    catalog, choice, currentModel, choose, contextUsage,
    nodes, busy, activeRunId, stopping, error,
    sessionId, sessions, projects, projectId, projectSessions,
    expandedProjects, init, addProject, toggleProject, switchSession, newSession, togglePinned, removeSession,
    send, rewrite, canRewrite, stop, control, paused, current, states, unread, draft, disconnected,
  }
})
