<script lang="ts">
import MarkdownIt from 'markdown-it'
import hljs from 'highlight.js/lib/common'
import 'highlight.js/styles/github.css'
import DOMPurify from 'dompurify'

// 只解析 Markdown，禁止原始 HTML 和自动加载外部图片。
const md = new MarkdownIt({ html: false, breaks: true }).disable('image')
const escapeHtml = md.utils.escapeHtml
md.renderer.rules.table_open = () => '<div class="table-scroll"><table>'
md.renderer.rules.table_close = () => '</table></div>'
md.renderer.rules.link_open = (tokens, index, options, _env, renderer) => {
  tokens[index]!.attrSet('target', '_blank')
  tokens[index]!.attrSet('rel', 'noopener noreferrer')
  return renderer.renderToken(tokens, index, options)
}

// 流式生成时围栏可能尚未闭合，未知语言按纯文本展示。
md.renderer.rules.fence = md.renderer.rules.code_block = (tokens, index) => {
  const { info, content } = tokens[index]!
  const language = info.trim().split(/\s+/)[0] || 'text'
  const code = hljs.getLanguage(language) && content.length < 50000
    ? hljs.highlight(content, { language, ignoreIllegals: true }).value
    : escapeHtml(content)
  return `<div class="code-block">
    <div class="code-bar"><span>${escapeHtml(language)}</span><button type="button">复制代码</button></div>
    <pre><code>${code}</code></pre></div>`
}
</script>

<script setup lang="ts">
import { computed } from 'vue'

const props = defineProps<{ text: string; streaming: boolean }>()
const html = computed(() => DOMPurify.sanitize(md.render(props.text), {
  USE_PROFILES: { html: true },
  ADD_ATTR: ['target'],
}))

async function copyCode(event: MouseEvent) {
  const button = event.target
  if (!(button instanceof HTMLButtonElement)) return
  const code = button.closest('.code-block')?.querySelector('code')
  if (!code) return
  try {
    await navigator.clipboard.writeText(code.textContent ?? '')
    button.textContent = '已复制'
  } catch {
    button.textContent = '复制失败，请手动复制'
  }
  setTimeout(() => { button.textContent = '复制代码' }, 1800)
}
</script>

<template>
  <div class="markdown" :class="{ streaming }" @click="copyCode" v-html="html"></div>
</template>

<style scoped>
.markdown { color: #242931; overflow-wrap: anywhere; }
.markdown :deep(:is(p, ul, ol, blockquote, .table-scroll, .code-block)) { margin: .85em 0; }
.markdown :deep(:is(h1, h2, h3, h4, h5, h6)) { margin: 1.45em 0 .6em; font-size: 1.08em; line-height: 1.45; font-weight: 600; color: #171b22; }
.markdown :deep(h1) { font-size: 1.5em; }
.markdown :deep(h2) { font-size: 1.3em; }
.markdown :deep(h3) { font-size: 1.15em; }
.markdown :deep(:is(ul, ol)) { padding-left: 1.6em; }
.markdown :deep(li + li) { margin-top: .3em; }
.markdown :deep(li > :is(ul, ol, p)) { margin: .3em 0; }
.markdown :deep(a) { color: #235dc8; text-underline-offset: 3px; }
.markdown :deep(blockquote) { padding-left: 1em; color: #586474; border-left: 3px solid #d5dce5; }
.markdown :deep(hr) { margin: 1.5em 0; border: 0; border-top: 1px solid #e5e8ed; }
.markdown :deep(code) { font: .9em/1.6 Consolas, monospace; }
.markdown :deep(:not(pre) > code) { background: #f0f2f5; border-radius: 5px; padding: .12em .34em; white-space: break-spaces; }
.markdown :deep(:is(.table-scroll, .code-block)) { overflow: auto; border: 1px solid #dfe4ea; border-radius: 10px; }
.markdown :deep(table) { width: 100%; border-collapse: collapse; font-size: 14px; text-align: left; }
.markdown :deep(:is(th, td)) { min-width: 7em; padding: 9px 13px; vertical-align: top; overflow-wrap: break-word; }
.markdown :deep(th) { background: #f6f8fa; font-weight: 600; }
.markdown :deep(td) { border-top: 1px solid #e8ebef; }
.markdown :deep(.code-bar) { display: flex; align-items: center; justify-content: space-between; gap: 12px; background: #f6f8fa; padding: 6px 14px; color: #596577; font-size: 12px; }
.markdown :deep(button) { flex: none; font: inherit; color: inherit; background: none; border: none; cursor: pointer; }
.markdown :deep(button:hover) { color: #235dc8; }
.markdown :deep(pre) { margin: 0; padding: 14px 16px; overflow: auto; line-height: 1.5; }
.markdown > :deep(:first-child) { margin-top: 0; }
.markdown > :deep(:last-child) { margin-bottom: 0; }
.streaming > :deep(p:last-child)::after { content: '▍'; animation: blink 1s infinite; }
@keyframes blink { 50% { opacity: 0; } }
@media (prefers-reduced-motion: reduce) {
  .streaming > :deep(p:last-child)::after { animation: none; }
}
</style>
