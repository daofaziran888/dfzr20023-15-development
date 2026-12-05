<template>
  <section class="page allocation-page" data-testid="allocation-workbench">
    <header class="page-head">
      <div>
        <h2>跨合同配货工作台</h2>
        <p class="page-desc">
          按合同编号批量确认收获批次分配，签发分项分配签收回执；收购商逐条签收，
          收获工作台凭签收凭据分车装车出库，重量台账与查询接口实时勾稽。
        </p>
      </div>
      <div class="page-actions">
        <button class="btn primary" data-testid="load-demo" type="button" @click="loadDemo">
          载入 H8 冲突场景
        </button>
        <button class="btn" data-testid="reset-ledger" type="button" @click="resetAll">重置台账</button>
        <button class="btn ghost" data-testid="reload" type="button" @click="reload">刷新</button>
      </div>
    </header>

    <p v-if="error" class="error-text al-banner" role="alert">
      {{ error }}
      <button class="link" type="button" @click="error = ''">关闭</button>
    </p>
    <p v-if="notice" class="al-notice" role="status">{{ notice }}</p>

    <div class="panel al-toolbar">
      <label class="al-batch-picker">
        <span>收获批次</span>
        <select v-model="selectedBatch" data-testid="batch-select" @change="checkResult = null">
          <option v-for="b in state?.batches ?? []" :key="b.code" :value="b.code">
            {{ b.code }} · {{ b.name }}（总量 {{ b.total_kg }}kg）
          </option>
        </select>
      </label>
      <p class="al-hint al-toolbar-hint">
        标准冲突场景：H8 有 900kg，S1 申请 500kg、S2 申请 400kg，S3 同时报送 100kg。
      </p>
    </div>

    <div v-if="batch" class="stat-row">
      <article class="stat-card">
        <span class="stat-label">批次总量</span>
        <strong class="stat-value">{{ batch.total_kg }}<small>kg</small></strong>
      </article>
      <article class="stat-card">
        <span class="stat-label">已分配预留</span>
        <strong class="stat-value">{{ batch.live_reserved_kg }}<small>kg</small></strong>
      </article>
      <article class="stat-card">
        <span class="stat-label">收购商已签收</span>
        <strong class="stat-value">{{ batch.signed_kg }}<small>kg</small></strong>
      </article>
      <article class="stat-card">
        <span class="stat-label">已装车出库</span>
        <strong class="stat-value">{{ batch.shipped_kg }}<small>kg</small></strong>
      </article>
      <article class="stat-card al-card-available">
        <span class="stat-label">可配余量</span>
        <strong class="stat-value">{{ batch.available_kg }}<small>kg</small></strong>
      </article>
      <article class="stat-card">
        <span class="stat-label">对账</span>
        <strong class="stat-value">
          <span :class="['al-badge', batch.reconciled ? 'ok' : 'bad']">
            {{ batch.reconciled ? '一致' : '异常' }}
          </span>
        </strong>
      </article>
    </div>

    <div v-if="batch" class="panel al-waterfall" data-testid="waterfall">
      <span class="al-waterfall-title">重量勾稽（kg）：</span>
      <span class="wf-chip">已出库 {{ batch.waterfall['已出库'] ?? 0 }}</span>
      <span class="wf-chip">已签收待装车 {{ batch.waterfall['已签收待装车'] ?? 0 }}</span>
      <span class="wf-chip">已分配待签收 {{ batch.waterfall['已分配待签收'] ?? 0 }}</span>
      <span class="wf-chip wf-free">可配余量 {{ batch.available_kg }}（含退回/改约 {{ batch.returned_kg }}）</span>
    </div>

    <!-- 批量确认 -->
    <section class="panel" data-testid="batch-confirm-panel">
      <h3>① 按合同编号批量确认合同分配</h3>
      <p class="al-hint">
        仓库一次提交多条合同；服务端在同一事务内按行序扣减 {{ selectedBatch }} 余量，
        每条分项签发分配签收回执并返回「实际可签重量」。合同与收购商的对应关系随回执固化，
        并发提交由事务锁与合同级防重保证一个合同不会重复消耗批次余量。
      </p>
      <div class="table-scroll">
        <table class="data-table al-form-table">
          <thead>
            <tr><th>合同编号</th><th>对应收购商</th><th>申请重量（kg）</th><th></th></tr>
          </thead>
          <tbody>
            <tr v-for="(row, idx) in formRows" :key="idx">
              <td>
                <input v-model="row.contract_code" class="al-input" list="contract-codes"
                       data-testid="form-contract" placeholder="S1" />
              </td>
              <td>{{ buyerOf(row.contract_code) || '未登记（可在提交时由台账补登）' }}</td>
              <td><input v-model="row.kg" class="al-input al-kg" inputmode="decimal"
                         data-testid="form-kg" placeholder="500" /></td>
              <td><button class="link" type="button" @click="removeFormRow(idx)">移除该行</button></td>
            </tr>
          </tbody>
        </table>
        <datalist id="contract-codes">
          <option v-for="c in state?.contracts ?? []" :key="c.code" :value="c.code" />
        </datalist>
      </div>
      <div class="page-actions">
        <button class="btn" type="button" data-testid="add-form-row" @click="addFormRow">+ 添加合同行</button>
        <button class="btn primary" type="button" data-testid="batch-submit"
                :disabled="submitting" @click="submitBatch">
          {{ submitting ? '批量确认提交中…' : '提交批量确认 · 签发分项回执' }}
        </button>
      </div>

      <div v-if="lastBundle" class="al-result" data-testid="batch-result">
        <h4>
          本次批量回执 · 确认单 #{{ lastBundle.id }}
          <span v-if="lastBundle.replayed" class="al-badge warn">幂等重放</span>
        </h4>
        <p :class="lastBundle.ok ? 'al-msg-ok' : 'error-text'">{{ lastBundle.message }}</p>
        <div class="table-scroll">
          <table class="data-table">
            <thead>
              <tr>
                <th>合同</th><th>收购商</th><th>申请</th><th>实际可签</th><th>缺口</th>
                <th>回执号</th><th>分项结果</th><th>说明</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="r in lastBundle.results" :key="`${r.contract_code}-${r.index ?? ''}-${r.receipt_no ?? 'x'}`">
                <td>{{ r.contract_code }}</td>
                <td>{{ r.buyer ?? '—' }}</td>
                <td>{{ r.requested_kg ?? '—' }}</td>
                <td><strong>{{ r.actual_signable_kg ?? 0 }}</strong></td>
                <td :class="{ 'error-text': (r.shortage_kg ?? 0) > 0 }">{{ r.shortage_kg ?? 0 }}</td>
                <td class="al-mono">{{ r.receipt_no ?? '—' }}</td>
                <td>
                  <span :class="['al-badge', resultBadgeClass(r)]">{{ resultBadgeText(r) }}</span>
                </td>
                <td class="al-msg-cell">{{ r.message }}</td>
              </tr>
            </tbody>
          </table>
        </div>
        <div class="page-actions">
          <button class="btn" type="button" data-testid="resend-bundle"
                  @click="resendBundle(lastBundle.id)">批量回执丢失 · 整批重发</button>
        </div>
      </div>
    </section>

    <!-- 合同视图 -->
    <section class="panel" data-testid="contract-panel">
      <h3>② 合同 ↔ 收购商对应与可签余额（经办人视图）</h3>
      <p class="al-hint">
        同一批量确认保留合同与收购商对应关系；S2 的签收证明不能替 S1 签收。
        遇到 S3 先占 100kg 导致 S2 差 100kg 时，可在此看到 S2 仍能签多少、缺口下一步如何办理。
      </p>
      <div class="al-contract-grid">
        <article v-for="c in contractsForBatch" :key="c.code" class="al-contract-card"
                 :data-testid="`contract-card-${c.code}`">
          <header class="al-contract-head">
            <strong>{{ c.code }}</strong>
            <span class="al-badge ok">{{ c.buyer }}</span>
          </header>
          <dl class="al-kv">
            <dt>合同数量</dt><dd>{{ c.demand_kg }}kg</dd>
            <dt>已分配</dt><dd>{{ c.allocated_kg }}kg</dd>
            <dt>仍可签收</dt><dd class="al-emph">{{ c.signable_now_kg }}kg</dd>
            <dt>待装车凭据</dt><dd>{{ c.shippable_now_kg }}kg</dd>
            <dt>已出库</dt><dd>{{ c.shipped_kg }}kg</dd>
            <dt>配货缺口</dt>
            <dd :class="{ 'error-text': c.gap_kg > 0 }">{{ c.gap_kg }}kg</dd>
          </dl>
          <ul class="al-next">
            <li v-for="(step, i) in c.next_steps" :key="i">{{ step }}</li>
          </ul>
          <div class="row-actions al-card-actions">
            <button class="link" type="button" :data-testid="`check-${c.code}`"
                    @click="checkOwnership(c)">核对同一笔重量归属</button>
            <button class="link" type="button" :data-testid="`reschedule-${c.code}`"
                    @click="openContractReschedule(c)">整笔改约</button>
          </div>
        </article>
        <p v-if="!contractsForBatch.length" class="empty-state">
          {{ selectedBatch }} 暂未关联登记合同，请先在上方批量确认中报送。
        </p>
      </div>

      <div v-if="checkResult" class="al-check" data-testid="loading-check">
        <h4>批次归属核对：{{ checkResult.contract.code }} @ {{ checkResult.batch.code }}</h4>
        <p v-if="!checkResult.ok" class="error-text">{{ checkResult.message }}</p>
        <div v-for="t in checkResult.targets" :key="`${t.receipt_no ?? 'none'}-${t.item_id}`"
             class="al-check-row">
          <span :class="['al-badge', ownershipClass(t.ownership)]">{{ ownershipLabel(t.ownership) }}</span>
          <span class="al-check-verdict">{{ t.verdict }}</span>
        </div>
      </div>
    </section>

    <!-- 待发台账 -->
    <section class="panel" data-testid="ledger-panel">
      <h3>③ 收获待发台账 · 分配签收回执（逐条签收 / 确认出库）</h3>
      <div class="table-scroll">
        <table class="data-table" data-testid="ledger-table">
          <thead>
            <tr>
              <th>回执号</th><th>合同</th><th>收购商</th><th>申请kg</th><th>实际可签</th>
              <th>已签收</th><th>已出库</th><th>待装车</th><th>仍可签</th><th>状态</th><th>操作</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="i in ledgerItems" :key="i.id" :data-testid="`ledger-row-${i.id}`"
                :data-status="i.stage">
              <td class="al-mono">
                {{ i.receipt_no ?? '—' }}
                <span v-if="i.resend_count > 0" class="al-resend">重发{{ i.resend_count }}次</span>
              </td>
              <td>{{ i.contract_code }}</td>
              <td>{{ i.buyer }}</td>
              <td>{{ i.requested_kg }}</td>
              <td><strong>{{ i.actual_signable_kg }}</strong></td>
              <td>{{ i.signed_kg }}</td>
              <td>{{ i.shipped_kg }}</td>
              <td>{{ i.shippable_kg }}</td>
              <td>{{ i.signable_remaining_kg }}</td>
              <td><span :class="['al-badge', stageClass(i.stage)]">{{ i.stage }}</span></td>
              <td class="row-actions al-row-actions">
                <template v-if="i.receipt_no">
                  <button class="link" type="button" :data-testid="`sign-${i.id}`"
                          :disabled="i.signable_remaining_kg <= 0" @click="openSign(i)">逐条签收</button>
                  <button class="link" type="button" :data-testid="`ship-${i.id}`"
                          :disabled="i.shippable_kg <= 0" @click="openShip(i)">确认出库/装车</button>
                  <button class="link" type="button" :data-testid="`release-${i.id}`"
                          :disabled="i.signable_remaining_kg <= 0" @click="openRelease(i)">释放余量</button>
                  <button class="link" type="button" :data-testid="`resend-${i.id}`"
                          @click="resendReceipt(i)">重发回执</button>
                </template>
                <span v-else class="error-text">{{ i.fail_reason || '分配失败，未签发回执' }}</span>
              </td>
            </tr>
            <tr v-if="!ledgerItems.length">
              <td colspan="11" class="empty-state">该批次暂无配货分项，请在上方提交批量确认。</td>
            </tr>
          </tbody>
        </table>
      </div>
    </section>

    <div class="al-two-col">
      <section class="panel">
        <h3>④ 装车出库单（仓库允许分车）</h3>
        <div class="table-scroll">
          <table class="data-table">
            <thead>
              <tr><th>装车单号</th><th>合同</th><th>收购商</th><th>实发kg</th><th>车牌 / 司机</th><th>时间</th></tr>
            </thead>
            <tbody>
              <tr v-for="s in state?.shipments ?? []" :key="s.id">
                <td class="al-mono">{{ s.ship_no }}</td>
                <td>{{ s.contract_code }}</td>
                <td>{{ s.buyer }}</td>
                <td><strong>{{ s.kg }}</strong></td>
                <td>{{ s.truck_no || '—' }} / {{ s.driver || '—' }}</td>
                <td>{{ s.created_at }}</td>
              </tr>
              <tr v-if="!(state?.shipments ?? []).length">
                <td colspan="6" class="empty-state">暂无装车出库记录。</td>
              </tr>
            </tbody>
          </table>
        </div>
      </section>
      <section class="panel">
        <h3>经办事件流</h3>
        <ul class="al-events">
          <li v-for="e in state?.events ?? []" :key="e.id">
            <time>{{ e.ts }}</time>
            <span class="al-event-kind">{{ eventKindLabel(e.kind) }}</span>
            <span>{{ e.detail }}</span>
          </li>
          <li v-if="!(state?.events ?? []).length"><span class="empty-state">暂无事件。</span></li>
        </ul>
      </section>
    </div>

    <details class="panel al-doc">
      <summary>场景与接口说明（H8 / S1 / S2 / S3）</summary>
      <div class="al-doc-body">
        <p>
          1）仓库在「批量确认」中一次提交 S1=500、S2=400；若 S3=100 已先占 H8 的 900kg，
          则 S1 全额 500、S2 实际可签 300（缺口 100），分项回执逐条返回实际可签重量。
        </p>
        <p>
          2）收购商在台账中对每张回执「逐条签收」，签收凭据与合同/收购商绑定，
          S2 的证明不能替 S1 签收；回执丢失用「重发回执/整批重发」，幂等不重复核销。
        </p>
        <p>
          3）收获工作台凭签收凭据「确认出库/装车」，同一回执可分多车（如 180+120）；
          装车重量不得超过已签收待装量，出库即扣减对应合同实发。
        </p>
        <p>
          4）「核对同一笔重量归属」显示 300kg 此刻是仍归 S2 预留可先出（reserved），
          还是已释放/改约退回批次余量可供重新分配（returned）；缺口 100kg 可「整笔改约」到 H9。
          释放与改约只动未签收重量，已签收/已出库量绝不会并回可售余量。
        </p>
        <p class="al-mono">
          接口前缀：/api/allocation（state、batch-confirm、receipts/&#123;no&#125;/sign、
          receipts/&#123;no&#125;/resend、submissions/&#123;id&#125;/resend、shipments、
          items/&#123;id&#125;/release、contracts/&#123;code&#125;/reschedule、loading-check、
          scenario/load、admin/reset）。核验脚本：backend/scripts/verify_allocation.py。
        </p>
      </div>
    </details>

    <!-- 操作弹窗 -->
    <div v-if="modal" class="modal-backdrop" data-testid="action-modal" @click.self="closeModal">
      <form class="modal al-modal" @submit.prevent="submitModal">
        <h3>{{ modalTitle }}</h3>
        <p v-if="modalError" class="error-text al-modal-error" role="alert">{{ modalError }}</p>

        <template v-if="modal.kind === 'sign' && modal.item">
          <p class="al-modal-context">
            回执 <span class="al-mono">{{ modal.item.receipt_no }}</span> ·
            合同 {{ modal.item.contract_code }} · 收购商「{{ modal.item.buyer }}」 ·
            剩余可签 {{ modal.item.signable_remaining_kg }}kg
          </p>
          <label class="create-field">
            <span>本次签收重量（kg）</span>
            <input v-model="form.kg" type="number" min="0" step="0.01" data-testid="modal-kg" required />
          </label>
          <label class="create-field">
            <span>签收凭据号（留空自动生成；跨合同复用他人凭据将被拒绝）</span>
            <input v-model="form.proof_no" data-testid="modal-proof" placeholder="PRF-..." />
          </label>
          <label class="create-field">
            <span>签收人</span>
            <input v-model="form.signer" data-testid="modal-signer" />
          </label>
        </template>

        <template v-else-if="modal.kind === 'ship' && modal.item">
          <p class="al-modal-context">
            回执 <span class="al-mono">{{ modal.item.receipt_no }}</span> ·
            合同 {{ modal.item.contract_code }} · 收购商「{{ modal.item.buyer }}」 ·
            已签收待装车 {{ modal.item.shippable_kg }}kg（可分多车）
          </p>
          <label class="create-field">
            <span>本车装车重量（kg）</span>
            <input v-model="form.kg" type="number" min="0" step="0.01" data-testid="modal-kg" required />
          </label>
          <label class="create-field">
            <span>车牌 / 车次号</span>
            <input v-model="form.truck_no" data-testid="modal-truck" placeholder="闽F-TRK-01" />
          </label>
          <label class="create-field">
            <span>司机</span>
            <input v-model="form.driver" data-testid="modal-driver" />
          </label>
          <label class="create-field">
            <span>关联签收凭据号（可选）</span>
            <input v-model="form.proof_no" data-testid="modal-ship-proof" />
          </label>
        </template>

        <template v-else-if="modal.kind === 'release' && modal.item">
          <p class="al-modal-context">
            回执 <span class="al-mono">{{ modal.item.receipt_no }}</span> ·
            合同 {{ modal.item.contract_code }} · 未签收可释放 {{ modal.item.signable_remaining_kg }}kg。
            已签收/已出库重量不能释放回池。
          </p>
          <label class="create-field">
            <span>释放重量（kg）</span>
            <input v-model="form.kg" type="number" min="0" step="0.01" data-testid="modal-kg" required />
          </label>
          <label class="create-field">
            <span>释放原因</span>
            <input v-model="form.reason" data-testid="modal-reason" placeholder="如：整笔改约，退回重新分配" />
          </label>
        </template>

        <template v-else-if="modal.kind === 'contractReschedule' && modal.contract">
          <p class="al-modal-context">
            合同 {{ modal.contract.code }} · 收购商「{{ modal.contract.buyer }}」 ·
            未出库 {{ modal.contract.outstanding_kg }}kg、配货缺口 {{ modal.contract.gap_kg }}kg。
            收购商可接受整笔改约；当前批次未签收部分将退回余量池。
          </p>
          <label class="create-field">
            <span>改约重量（kg）</span>
            <input v-model="form.kg" type="number" min="0" step="0.01" data-testid="modal-kg" required />
          </label>
          <label class="create-field">
            <span>目标批次</span>
            <input v-model="form.target_batch" data-testid="modal-target-batch" placeholder="H9" />
          </label>
          <label class="create-field">
            <span>目标交期</span>
            <input v-model="form.target_date" data-testid="modal-target-date" placeholder="2026-12-20" />
          </label>
          <label class="create-field">
            <span>改约原因</span>
            <input v-model="form.reason" data-testid="modal-reason" />
          </label>
        </template>

        <div class="page-actions">
          <button class="btn" type="button" data-testid="modal-cancel" @click="closeModal">取消</button>
          <button class="btn primary" type="submit" data-testid="modal-confirm" :disabled="busy">
            {{ busy ? '提交中…' : '确认提交' }}
          </button>
        </div>
      </form>
    </div>
  </section>
</template>

<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { useRoute } from 'vue-router'

import {
  allocationApi,
  type AllocItem,
  type AllocState,
  type ConfirmBundle,
  type ContractView,
  type LoadingCheck,
  type BatchFormRow,
  type ItemResult,
} from '@/api/allocation'

const route = useRoute()
const initialBatch = typeof route.query.batch === 'string' && route.query.batch ? route.query.batch : 'H8'

const state = ref<AllocState | null>(null)
const selectedBatch = ref<string>(initialBatch)
const error = ref('')
const notice = ref('')
const submitting = ref(false)
const busy = ref(false)
const lastBundle = ref<ConfirmBundle | null>(null)
const checkResult = ref<LoadingCheck | null>(null)
const formRows = ref<BatchFormRow[]>([
  { contract_code: 'S1', kg: '500' },
  { contract_code: 'S2', kg: '400' },
])

type ModalKind = 'sign' | 'ship' | 'release' | 'contractReschedule'
interface ModalState {
  kind: ModalKind
  item?: AllocItem
  contract?: ContractView
}
const modal = ref<ModalState | null>(null)
const modalError = ref('')
const form = ref({
  kg: '',
  proof_no: '',
  signer: '',
  truck_no: '',
  driver: '',
  reason: '',
  target_batch: 'H9',
  target_date: '',
})

const batch = computed(() => state.value?.batches.find((b) => b.code === selectedBatch.value) ?? null)
const contractsForBatch = computed(() =>
  (state.value?.contracts ?? []).filter((c) => c.batch_codes.includes(selectedBatch.value)),
)
const ledgerItems = computed(() =>
  (state.value?.items ?? [])
    .filter((i) => i.batch_code === selectedBatch.value)
    .sort((a, b) => a.id - b.id),
)

const modalTitle = computed(() => {
  switch (modal.value?.kind) {
    case 'sign': return '收购商逐条签收分配回执'
    case 'ship': return '收获工作台 · 确认装车出库'
    case 'release': return '释放未签收余量回批次池'
    case 'contractReschedule': return '合同整笔改约'
    default: return '操作'
  }
})

function errMsg(error: unknown): string {
  return error instanceof Error ? error.message : '操作失败，请重试'
}

function buyerOf(code: string): string {
  return state.value?.contracts.find((c) => c.code === code)?.buyer ?? ''
}

function stageClass(stage: string): string {
  if (stage === '已出库') return 'ok'
  if (stage === '部分出库' || stage === '部分签收') return 'warn'
  if (stage === '已签收') return 'ok'
  if (stage === '已分配') return 'info'
  if (stage === '分配失败') return 'bad'
  if (stage === '已释放' || stage === '已改约') return 'muted'
  return 'info'
}

function ownershipClass(ownership: string): string {
  if (ownership === 'reserved') return 'ok'
  if (ownership === 'returned') return 'warn'
  if (ownership === 'failed') return 'bad'
  return 'muted'
}

function ownershipLabel(ownership: string): string {
  switch (ownership) {
    case 'reserved': return '仍归本合同 · 可先出'
    case 'returned': return '已退回 · 可重新分配'
    case 'failed': return '分配失败'
    default: return '无回执'
  }
}

function resultBadgeClass(r: ItemResult): string {
  if (!r.ok) return 'bad'
  if (r.code === 'PARTIAL_ALLOCATED' || (r.shortage_kg ?? 0) > 0) return 'warn'
  return 'ok'
}

function resultBadgeText(r: ItemResult): string {
  if (!r.ok) return r.code === 'CONTRACT_ALREADY_ALLOCATED' ? '重复拦截' : (r.code ?? '失败')
  if (r.code === 'PARTIAL_ALLOCATED') return '部分分配'
  return '已签发'
}

function eventKindLabel(kind: string): string {
  const map: Record<string, string> = {
    batch_confirm: '批量确认',
    receipt_issued: '签发回执',
    buyer_sign: '收购商签收',
    shipment_out: '装车出库',
    receipt_resend: '回执重发',
    batch_receipt_resend: '整批重发',
    release: '释放余量',
    reschedule: '整笔改约',
    reset: '台账重置',
    contract_upsert: '合同登记',
    batch_register: '批次登记',
    confirm_duplicate_blocked: '并发防重',
    confirm_failed: '分配失败',
  }
  return map[kind] ?? kind
}

let requestSeq = 0
async function reload(): Promise<void> {
  const seq = ++requestSeq
  error.value = ''
  try {
    const snapshot = await allocationApi.state()
    if (seq !== requestSeq) return
    state.value = snapshot
    if (!snapshot.batches.some((b) => b.code === selectedBatch.value) && snapshot.batches.length) {
      selectedBatch.value = snapshot.batches[0].code
    }
  } catch (exc) {
    if (seq === requestSeq) error.value = errMsg(exc)
  }
}

async function loadDemo(): Promise<void> {
  error.value = ''
  notice.value = ''
  try {
    await allocationApi.reset()
    const result = await allocationApi.loadScenario()
    if (!result.ok) throw new Error(result.message)
    selectedBatch.value = 'H8'
    checkResult.value = null
    lastBundle.value = null
    await reload()
    notice.value = result.message || 'H8 冲突场景已载入：S3 占 100kg，S1 500kg，S2 实际可签 300kg、缺口 100kg。'
  } catch (exc) {
    error.value = errMsg(exc)
  }
}

async function resetAll(): Promise<void> {
  error.value = ''
  notice.value = ''
  try {
    state.value = await allocationApi.reset()
    lastBundle.value = null
    checkResult.value = null
    selectedBatch.value = 'H8'
    notice.value = '配货台账已重置为标准初始数据：H8=900kg，S1/S2/S3 合同对应关系已就位。'
  } catch (exc) {
    error.value = errMsg(exc)
  }
}

function addFormRow(): void {
  formRows.value.push({ contract_code: '', kg: '' })
}

function removeFormRow(index: number): void {
  formRows.value.splice(index, 1)
}

async function submitBatch(): Promise<void> {
  error.value = ''
  const rows = formRows.value.filter((r) => r.contract_code.trim() !== '')
  if (!rows.length) {
    error.value = '请至少填写一行合同编号与申请重量。'
    return
  }
  for (const row of rows) {
    const kg = Number(row.kg)
    if (!row.kg.trim() || !Number.isFinite(kg) || kg <= 0) {
      error.value = `合同 ${row.contract_code} 的申请重量必须是大于 0 的数字（kg）。`
      return
    }
  }
  submitting.value = true
  try {
    const bundle = await allocationApi.confirmBatch({
      batch_code: selectedBatch.value,
      operator: '配货工作台',
      items: rows.map((r) => ({ contract_code: r.contract_code.trim(), requested_kg: Number(r.kg) })),
    })
    if (!bundle.ok) throw new Error(bundle.message)
    lastBundle.value = bundle
    notice.value = bundle.message
    await reload()
  } catch (exc) {
    error.value = errMsg(exc)
  } finally {
    submitting.value = false
  }
}

async function resendBundle(submissionId: number): Promise<void> {
  error.value = ''
  try {
    const result = await allocationApi.resendSubmission(submissionId)
    if (!result.ok) throw new Error(result.message)
    notice.value = result.message
    await reload()
  } catch (exc) {
    error.value = errMsg(exc)
  }
}

async function resendReceipt(item: AllocItem): Promise<void> {
  if (!item.receipt_no) return
  error.value = ''
  try {
    const result = await allocationApi.resendReceipt(item.receipt_no)
    if (!result.ok) throw new Error(result.message)
    notice.value = result.message
    await reload()
  } catch (exc) {
    error.value = errMsg(exc)
  }
}

async function checkOwnership(contract: ContractView): Promise<void> {
  error.value = ''
  try {
    checkResult.value = await allocationApi.loadingCheck(selectedBatch.value, contract.code)
    if (!checkResult.value.ok) error.value = checkResult.value.message || '归属核对失败'
  } catch (exc) {
    error.value = errMsg(exc)
  }
}

function openSign(item: AllocItem): void {
  modalError.value = ''
  form.value = {
    kg: String(item.signable_remaining_kg || ''),
    proof_no: '',
    signer: item.buyer,
    truck_no: '', driver: '', reason: '', target_batch: 'H9', target_date: '',
  }
  modal.value = { kind: 'sign', item }
}

function openShip(item: AllocItem): void {
  modalError.value = ''
  form.value = {
    kg: String(item.shippable_kg || ''),
    proof_no: '',
    signer: '',
    truck_no: '', driver: '', reason: '', target_batch: 'H9', target_date: '',
  }
  modal.value = { kind: 'ship', item }
}

function openRelease(item: AllocItem): void {
  modalError.value = ''
  form.value = {
    kg: String(item.signable_remaining_kg || ''),
    proof_no: '', signer: '', truck_no: '', driver: '',
    reason: '经办人释放未签收余量', target_batch: 'H9', target_date: '',
  }
  modal.value = { kind: 'release', item }
}

function openContractReschedule(contract: ContractView): void {
  modalError.value = ''
  form.value = {
    kg: String(contract.outstanding_kg > 0 ? contract.outstanding_kg : contract.gap_kg || ''),
    proof_no: '', signer: '', truck_no: '', driver: '',
    reason: '收购商接受整笔改约', target_batch: 'H9', target_date: '',
  }
  modal.value = { kind: 'contractReschedule', contract }
}

function closeModal(): void {
  modal.value = null
  modalError.value = ''
}

async function submitModal(): Promise<void> {
  const current = modal.value
  if (!current) return
  modalError.value = ''
  busy.value = true
  try {
    let result
    if (current.kind === 'sign' && current.item?.receipt_no) {
      result = await allocationApi.signReceipt(current.item.receipt_no, {
        kg: form.value.kg,
        proof_no: form.value.proof_no.trim() || undefined,
        signer: form.value.signer.trim() || undefined,
        buyer: current.item.buyer,
        contract_code: current.item.contract_code,
      })
    } else if (current.kind === 'ship' && current.item?.receipt_no) {
      result = await allocationApi.createShipment({
        receipt_no: current.item.receipt_no,
        kg: form.value.kg,
        truck_no: form.value.truck_no.trim() || undefined,
        driver: form.value.driver.trim() || undefined,
        proof_no: form.value.proof_no.trim() || undefined,
        operator: '收获工作台',
      })
    } else if (current.kind === 'release' && current.item) {
      result = await allocationApi.releaseItem(current.item.id, {
        kg: form.value.kg,
        reason: form.value.reason.trim() || '经办人释放未签收余量',
        operator: '经办人',
      })
    } else if (current.kind === 'contractReschedule' && current.contract) {
      result = await allocationApi.rescheduleContract(current.contract.code, {
        batch_code: selectedBatch.value,
        kg: form.value.kg,
        target_batch: form.value.target_batch.trim(),
        target_date: form.value.target_date.trim() || undefined,
        reason: form.value.reason.trim() || '收购商接受整笔改约',
        operator: '经办人',
      })
    } else {
      throw new Error('未知操作')
    }
    if (!result.ok) {
      modalError.value = result.message || '操作被业务规则拒绝'
      return
    }
    notice.value = result.message || '操作成功'
    closeModal()
    await reload()
  } catch (exc) {
    modalError.value = errMsg(exc)
  } finally {
    busy.value = false
  }
}

onMounted(reload)
</script>
