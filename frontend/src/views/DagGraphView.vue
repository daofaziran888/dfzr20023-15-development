<template>
  <section class="page" :data-module="meta.key">
    <header class="page-head">
      <div>
        <h2>{{ meta.name }}</h2>
        <p class="page-desc">{{ meta.desc }}</p>
      </div>
      <div class="page-actions">
        <button class="btn primary" data-testid="open-create" @click="openCreate">登记{{ meta.entity }}</button>
        <button class="btn" data-testid="export" @click="exportRows">导出{{ meta.name }}清单</button>
      </div>
    </header>

    <div class="stat-row">
      <article v-for="item in stats" :key="item.label" class="stat-card">
        <span class="stat-label">{{ item.label }}</span>
        <strong class="stat-value">{{ item.value }}</strong>
      </article>
    </div>

    <!-- DAG溯源链路可视化 -->
    <div class="dag-container">
      <h3>溯源链路图谱</h3>
      <div class="dag-canvas">
        <svg :viewBox="`0 0 ${svgWidth} ${svgHeight}`" class="dag-svg">
          <!-- 节点 -->
          <g v-for="(node, idx) in dagNodes" :key="node.id">
            <rect :x="node.x" :y="node.y" :width="nodeWidth" :height="nodeHeight"
                  rx="6" :fill="node.abnormal ? '#fef0f0' : '#f0f9ff'"
                  :stroke="node.abnormal ? '#f56c6c' : '#409eff'"
                  stroke-width="2" />
            <text :x="node.x + nodeWidth / 2" :y="node.y + 16"
                  text-anchor="middle" font-size="11" font-weight="bold">{{ node.label }}</text>
            <text :x="node.x + nodeWidth / 2" :y="node.y + 32"
                  text-anchor="middle" font-size="10" fill="#666">{{ node.detail }}</text>
          </g>
          <!-- 连线 -->
          <line v-for="edge in dagEdges" :key="edge.id"
                :x1="edge.x1" :y1="edge.y1" :x2="edge.x2" :y2="edge.y2"
                stroke="#ccc" stroke-width="1.5" marker-end="url(#arrow)" />
          <!-- 箭头标记 -->
          <defs>
            <marker id="arrow" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="6" markerHeight="6" orient="auto">
              <path d="M 0 0 L 10 5 L 0 10 z" fill="#999" />
            </marker>
          </defs>
        </svg>
      </div>
      <p class="dag-legend">
        <span class="legend-dot good"></span> 已确认溯源链
        <span class="legend-dot bad"></span> 异常链路
      </p>
    </div>

    <!-- 数据表格 -->
    <div class="table-scroll" style="margin-top:20px"><table class="data-table">
      <thead><tr>
        <th v-for="col in meta.fields" :key="col">{{ col }}</th>
        <th>状态</th><th>操作</th>
      </tr></thead>
      <tbody>
        <tr v-for="row in rows" :key="String(row.id)" :data-testid="`row-${row.id}`">
          <td v-for="col in meta.fields" :key="col">{{ row[col] ?? '—' }}</td>
          <td>{{ row.status }}</td>
          <td class="row-actions">
            <button v-for="act in meta.actions" :key="act" class="link"
                    :data-testid="`action-${row.id}-${act}`" @click="runAction(act, row)">{{ act }}</button>
            <button class="link" @click="navigateTo('aquafarm', String(row['养殖区'] ?? ''))">→ 养殖区</button>
            <button class="link" @click="navigateTo('feed_log', String(row['饲料批次'] ?? ''))">→ 饲料</button>
          </td>
        </tr>
        <tr v-if="!rows.length"><td :colspan="meta.fields.length+2">暂无数据</td></tr>
      </tbody>
    </table></div>

    <div v-if="showCreate" class="modal-backdrop" data-testid="create-modal">
      <form class="modal" @submit.prevent="submitCreate">
        <h3>登记{{ meta.entity }}</h3>
        <label v-for="field in meta.fields" :key="field" class="create-field">
          <span>{{ field }}</span>
          <input v-model="createValues[field]" :data-testid="`create-${field}`"
                 :required="['产品批次','溯源码','养殖区'].includes(field)" />
        </label>
        <div class="page-actions">
          <button class="btn" type="button" @click="showCreate = false">取消</button>
          <button class="btn primary" type="submit" :disabled="creating">确认登记</button>
        </div>
      </form>
    </div>

    <footer class="page-foot">
      <span>共 {{ total }} 条{{ meta.name }}记录</span>
      <span v-if="errorMessage" class="error-text">{{ errorMessage }}</span>
    </footer>
  </section>
</template>

<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { useRouter } from 'vue-router'
import {
  createEntry, downloadEntries, listEntries,
  moduleMeta, runAction as applyAction,
} from '@/api/backend-service'
import type { EntryRow } from '@/data/types'

const props = defineProps<{ moduleKey: string }>()
const router = useRouter()
const meta = moduleMeta(props.moduleKey)
const rows = ref<EntryRow[]>([])
const total = ref(0)
const errorMessage = ref('')
const showCreate = ref(false)
const creating = ref(false)
const createValues = ref<Record<string, string>>({})

const nodeWidth = 130
const nodeHeight = 45
const svgWidth = 800
const svgHeight = 250

const stats = computed(() => [
  { label: meta.metrics[0], value: total.value },
  { label: meta.metrics[1], value: rows.value.filter(r => r.status === '待确认').length },
  { label: meta.metrics[2], value: rows.value.filter(r => r.status === '已确认').length },
])

const dagNodes = computed(() => {
  const topRows = rows.value.slice(0, 5)
  const cols = topRows.length
  const spacing = (svgWidth - 60) / cols
  return topRows.map((r, i) => ({
    id: r.id,
    label: String(r['产品批次'] || r['溯源码'] || '').substring(0, 15),
    detail: r['质检结果'] || r.status || '',
    x: 30 + i * spacing + (spacing - nodeWidth) / 2,
    y: 30,
    abnormal: Boolean(r.abnormal),
  }))
})

const dagEdges = computed(() => {
  const nodes = dagNodes.value
  return nodes.slice(0, -1).map((n, i) => ({
    id: `e${i}`,
    x1: n.x + nodeWidth,
    y1: n.y + nodeHeight / 2,
    x2: nodes[i + 1].x,
    y2: nodes[i + 1].y + nodeHeight / 2,
  }))
})

function navigateTo(target: string, zoneId?: string) {
  const path = zoneId ? `/${target}?zone=${zoneId}` : `/${target}`
  router.push(path)
}

async function openCreate() {
  createValues.value = Object.fromEntries(meta.fields.map(f => [f, '']))
  showCreate.value = true
}
async function submitCreate() {
  creating.value = true; errorMessage.value = ''
  try {
    const result = await createEntry(meta.key, createValues.value)
    if (!result.ok) throw new Error(result.message)
    showCreate.value = false; await reload()
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '登记失败'
  } finally { creating.value = false }
}
async function runAction(action: string, row: EntryRow) {
  errorMessage.value = ''
  try {
    const result = await applyAction(meta.key, Number(row.id), action)
    if (!result.ok) throw new Error(result.message)
    await reload()
  } catch (error) { errorMessage.value = error instanceof Error ? error.message : '操作失败' }
}
async function exportRows() {
  try { await downloadEntries(meta.key, {}) }
  catch (error) { errorMessage.value = error instanceof Error ? error.message : '导出失败' }
}
let reqNo = 0
async function reload() {
  const cur = ++reqNo; errorMessage.value = ''
  try {
    const result = await listEntries(meta.key)
    if (cur !== reqNo) return
    rows.value = result.items; total.value = result.total
  } catch (error) {
    if (cur === reqNo) errorMessage.value = error instanceof Error ? error.message : '读取失败'
  }
}
onMounted(reload)
</script>