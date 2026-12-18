<script setup lang="ts">
import { ref } from 'vue'
import { useChatStore } from '../stores/chat'
import type { ProjectInfo, SessionInfo } from '../api/chat'
import AppIcon from './AppIcon.vue'
import ProjectMemory from './ProjectMemory.vue'

const store = useChatStore()
const memory = ref<ProjectInfo>()

function confirmDelete(session: SessionInfo) {
  const name = session.title || '新对话'
  if (window.confirm('确定删除「' + name + '」及其中的全部聊天记录？')) {
    void store.removeSession(session.session_id)
  }
}
</script>

<template>
  <aside class="panel">
    <header class="panel-header">
      <h2 class="panel-title">项目</h2>
      <button
        type="button"
        class="icon-button"
        title="选择文件夹添加项目"
        aria-label="选择文件夹添加项目"
        :disabled="store.busy"
        @click="store.addProject()"
      >
        <AppIcon name="plus" />
      </button>
    </header>

    <div class="rows">
      <section v-for="project in store.projects" :key="project.id">
        <div class="project-line">
          <button
            type="button"
            class="project"
            :title="project.path"
            :aria-expanded="store.expandedProjects.has(project.id)"
            @click="store.toggleProject(project.id)"
          >
            <span class="chevron" aria-hidden="true">{{ store.expandedProjects.has(project.id) ? '▾' : '▸' }}</span>
            <span class="r-title">{{ project.name }}</span>
          </button>
          <button class="icon-button" type="button" :aria-label="project.name + ' 项目记忆'"
            title="项目记忆" @click="memory = project">
            <AppIcon name="book" />
          </button>
        </div>
        <template v-if="store.expandedProjects.has(project.id)">
          <button
            type="button"
            class="new-chat"
            :disabled="store.busy"
            @click="store.newSession(project.id)"
          >
            <AppIcon name="plus" />新对话
          </button>
          <div
            v-for="session in store.projectSessions[project.id] ?? []"
            :key="session.session_id"
            class="row"
            :class="{ current: session.session_id === store.sessionId }"
          >
            <button
              type="button"
              class="session-title"
              :title="session.title || '新对话'"
              :aria-current="session.session_id === store.sessionId ? 'true' : undefined"
              :disabled="store.busy"
              @click="store.switchSession(session)"
            >
              <AppIcon v-if="session.pinned" name="pin" class="pinned-mark" />
              <span v-if="session.pinned" class="sr-only">已置顶</span>
              <span v-if="store.states.get(session.session_id)?.status === 'paused' || store.states.get(session.session_id)?.status === 'pausing'"
                title="已请求暂停" class="pause-mark">Ⅱ</span>
              <span v-else-if="store.states.get(session.session_id)?.run_id" class="working" title="运行中" />
              <span v-else-if="store.unread.has(session.session_id)" class="unread" title="有新回复" />
              <span class="r-title">{{ session.title || '新对话' }}</span>
            </button>
            <div class="row-actions">
              <button
                type="button"
                class="icon-button"
                aria-label="置顶对话"
                :title="session.pinned ? '取消置顶' : '置顶对话'"
                :aria-pressed="session.pinned"
                :disabled="store.busy"
                @click="store.togglePinned(session)"
              >
                <AppIcon name="pin" />
              </button>
              <button
                type="button"
                class="icon-button delete"
                aria-label="删除对话"
                title="删除对话"
                :disabled="store.busy"
                @click="confirmDelete(session)"
              >
                <AppIcon name="trash" />
              </button>
            </div>
          </div>
        </template>
      </section>
    </div>
  </aside>
  <ProjectMemory v-if="memory" :project="memory" @close="memory = undefined" />
</template>

<style scoped>
.pause-mark { color: #8a672d; font-size: 11px; }
.working, .unread { flex: none; border-radius: 50%; }
.working { width: 11px; height: 11px; border: 2px solid #bdd0fa; border-top-color: #326af6; animation: spin .85s linear infinite; }
.unread { width: 7px; height: 7px; background: #326af6; }
@keyframes spin { to { transform: rotate(360deg); } }
.panel { width: 220px; flex: none; background: #fbfcfd; border-right: 1px solid #eef0f3; padding: 14px 10px; display: flex; flex-direction: column; gap: 8px; }
.panel-header { display: flex; align-items: center; justify-content: space-between; }
.panel-title { margin: 0 4px; font-size: 15px; color: #1f2329; }
.rows { flex: 1; min-height: 0; overflow-y: auto; }
.project, .new-chat, .session-title { display: flex; align-items: center; gap: 6px; width: 100%; min-width: 0; padding: 8px; border: 0; background: transparent; border-radius: 8px; font: inherit; font-size: 13px; color: #3f4550; text-align: left; cursor: pointer; }
.project { font-weight: 600; }
.project-line { display: flex; align-items: center; }
.project-line .icon-button { flex: none; color: #68778d; }
.chevron { width: 12px; flex: none; color: #6b7280; }
.new-chat { padding-left: 22px; color: #235bd7; }
.project:hover, .new-chat:hover, .row:hover { background: #f0f2f5; }
.row { display: flex; align-items: center; margin: 2px 0 2px 12px; border-radius: 8px; }
.row.current { background: #e9f1ff; }
.row.current .session-title { color: #235bd7; font-weight: 600; }
.session-title { flex: 1; }
.r-title { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.row-actions { display: flex; flex: none; width: 0; overflow: hidden; opacity: 0; pointer-events: none; }
.row:hover .row-actions, .row:has(:focus-visible) .row-actions { width: auto; opacity: 1; pointer-events: auto; padding-right: 2px; }
.icon-button { width: 26px; height: 26px; display: grid; place-items: center; padding: 0; border: 0; border-radius: 6px; color: #4b5563; background: transparent; cursor: pointer; }
.icon-button:hover { background: #e4e9f1; }
.icon-button[aria-pressed="true"] { color: #235bd7; }
.icon-button.delete:hover { color: #b42318; background: #feeceb; }
.icon { width: 14px; height: 14px; flex: none; }
button:disabled { opacity: 0.55; cursor: default; }
button:focus-visible { outline: 2px solid #3370ff; outline-offset: -2px; }
.sr-only { position: absolute; width: 1px; height: 1px; overflow: hidden; clip-path: inset(50%); }
@media (hover: none) {
  .row.current .row-actions { width: auto; opacity: 1; pointer-events: auto; padding-right: 2px; }
}
</style>
