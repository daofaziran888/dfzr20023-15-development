<template>
  <section class="page" :data-module="meta.key">
    <header class="page-head">
      <div>
        <h2>{{ meta.name }}</h2>
        <p class="page-desc">{{ meta.desc }}</p>
      </div>
      <div class="page-actions">
        <button v-if="meta.key === 'harvest'" class="btn primary" type="button"
                data-testid="open-allocation-workbench"
                @click="router.push('/allocation?batch=H8')">
          跨合同配货 · 确认出库
        </button>
        <button class="btn" :class="{ primary: meta.key !== 'harvest' }" data-testid="open-create" @click="openCreate">登记{{ meta.entity }}</button>
        <button class="btn" data-testid="export" @click="exportRows">导出{{ meta.name }}清单</button>
      </div>
    </header>

    <div class="stat-row">
      <article v-for="item in stats" :key="item.label" class="stat-card">
        <span class="stat-label">{{ item.label }}</span>
        <strong class="stat-value">{{ item.value }}</strong>
      </article>
    </div>

    <div class="timeline-container">
      <h3>{{ meta.name }}时间线</h3>
      <div class="timeline">
        <div v-for="(row, idx) in sortedRows" :key="String(row.id)" class="timeline-item"
             :class="{ 'timeline-abnormal': row.abnormal }">
          <div class="timeline-marker">{{ idx + 1 }}</div>
          <div class="timeline-content">
            <div class="timeline-header">
              <span class="timeline-date">{{ row[dateField] || row.date || '—' }}</span>
              <span class="timeline-status" :class="'status-' + row.status">{{ row.status }}</span>
            </div>
            <div class="timeline-details">
              <span v-for="field in displayFields" :key="field" class="timeline-tag">
                <strong>{{ field }}:</strong> {{ row[field] || '—' }}
              </span>
            </div>
            <div class="timeline-actions">
              <button v-for="action in meta.actions" :key="action" class="link"
                      :data-testid="`action-${row.id}-${action}`"
                      @click="runAction(action, row)">{{ action }}</button>
              <button v-if="meta.key === 'harvest'" class="link"
                      @click="navigateTo('aquafarm', String(row['养殖区'] ?? ''))">
                → 养殖区
              </button>
              <button v-if="meta.key === 'disease_ctrl'" class="link"
                      @click="navigateTo('aquafarm', String(row['养殖区'] ?? ''))">
                → 养殖区
              </button>
            </div>
          </div>
        </div>
      </div>
    </div>

    <div v-if="showCreate" class="modal-backdrop" data-testid="create-modal">
      <form class="modal" @submit.prevent="submitCreate">
        <h3>登记{{ meta.entity }}</h3>
        <label v-for="field in meta.fields" :key="field" class="create-field">
          <span>{{ field }}</span>
          <input v-model="createValues[field]" :data-testid="`create-${field}`"
                 :required="['收获日期','养殖区','出塘规格','养殖区','病症描述','用药名称'].includes(field)" />
        </label>
        <div class="page-actions">
          <button class="btn" type="button" @click="showCreate = false">取消</button>
          <button class="btn primary" data-testid="submit-create" type="submit" :disabled="creating">
            {{ creating ? '提交中…' : '确认登记' }}
          </button>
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

const dateField = computed(() => meta.fields.find(f => f.includes('日期') || f.includes('时间')) || meta.fields[0])
const displayFields = computed(() => meta.fields.slice(1, 5))

const sortedRows = computed(() =>
  [...rows.value].sort((a, b) => {
    const da = String(a[dateField.value] || '')
    const db = String(b[dateField.value] || '')
    return db.localeCompare(da)
  })
)

const stats = computed(() => [
  { label: meta.metrics[0], value: total.value },
  { label: meta.metrics[1], value: rows.value.filter(r => r.status === meta.statuses[1]).length },
  { label: meta.metrics[2], value: rows.value.filter(r => r.status === '已确认').length },
])

function navigateTo(moduleKey: string, zoneId?: string) {
  const path = zoneId ? `/${moduleKey}?zone=${zoneId}` : `/${moduleKey}`
  router.push(path)
}

async function openCreate() {
  createValues.value = Object.fromEntries(meta.fields.map(f => [f, '']))
  showCreate.value = true
}

async function submitCreate() {
  creating.value = true
  errorMessage.value = ''
  try {
    const result = await createEntry(meta.key, createValues.value)
    if (!result.ok) throw new Error(result.message)
    showCreate.value = false
    await reload()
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
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '操作失败'
  }
}

async function exportRows() {
  errorMessage.value = ''
  try { await downloadEntries(meta.key, {}) }
  catch (error) { errorMessage.value = error instanceof Error ? error.message : '导出失败' }
}

let reqNo = 0
async function reload() {
  const cur = ++reqNo
  errorMessage.value = ''
  try {
    const result = await listEntries(meta.key)
    if (cur !== reqNo) return
    rows.value = result.items
    total.value = result.total
  } catch (error) {
    if (cur === reqNo) errorMessage.value = error instanceof Error ? error.message : '读取失败'
  }
}

onMounted(reload)
</script>