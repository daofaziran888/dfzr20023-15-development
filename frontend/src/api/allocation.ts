/** 跨合同配货工作台接口封装：批量分配、签收回执、逐条签收、分车出库、改约重发。 */
import { fetchJson, request } from './client'

export interface Signoff {
  id: number
  item_id: number
  receipt_no: string
  contract_code: string
  buyer: string
  kg: number
  signer: string
  proof_no: string
  created_at: string
}

export interface Shipment {
  id: number
  ship_no: string
  item_id: number
  receipt_no: string
  contract_code: string
  buyer: string
  kg: number
  truck_no: string
  driver: string
  operator: string
  proof_no: string
  created_at: string
}

export interface AllocItem {
  id: number
  submission_id: number
  batch_code: string
  contract_code: string
  buyer: string
  variety: string
  requested_kg: number
  allocated_kg: number
  shortage_kg: number
  status: string
  fail_reason: string
  receipt_no: string | null
  resend_count: number
  signed_kg: number
  shipped_kg: number
  released_kg: number
  rescheduled_kg: number
  reschedule_target: string
  created_at: string
  updated_at: string
  actual_signable_kg: number
  live_kg: number
  signable_remaining_kg: number
  shippable_kg: number
  stage: string
  signoffs: Signoff[]
  shipments: Shipment[]
}

export interface BatchBalance {
  code: string
  name: string
  harvest_ref: string
  total_kg: number
  allocated_gross_kg: number
  live_reserved_kg: number
  available_kg: number
  signed_kg: number
  shipped_kg: number
  signed_unshipped_kg: number
  unsigned_live_kg: number
  released_kg: number
  rescheduled_kg: number
  returned_kg: number
  reconciled: boolean
  waterfall: Record<string, number>
  items?: AllocItem[]
  shipments?: Shipment[]
}

export interface RescheduleRecord {
  id: number
  ref_no: string
  contract_code: string
  batch_code: string
  item_id: number | null
  kg: number
  freed_kg: number
  gap_kg: number
  target_batch: string
  target_date: string
  reason: string
  operator: string
  created_at: string
}

export interface ContractView {
  exists?: boolean
  ok?: boolean
  message?: string
  code: string
  contract_no: string
  buyer: string
  variety: string
  demand_kg: number
  allocated_kg: number
  live_kg: number
  signed_kg: number
  shipped_kg: number
  signable_now_kg: number
  shippable_now_kg: number
  gap_kg: number
  outstanding_kg: number
  batch_codes: string[]
  items: AllocItem[]
  reschedules: RescheduleRecord[]
  next_steps: string[]
}

export interface AllocEvent {
  id: number
  ts: string
  kind: string
  ref: string
  detail: string
}

export interface AllocState {
  ok: boolean
  batches: BatchBalance[]
  contracts: ContractView[]
  items: AllocItem[]
  submissions: Array<Record<string, unknown>>
  shipments: Shipment[]
  reschedules: RescheduleRecord[]
  events: AllocEvent[]
}

export interface ItemResult {
  ok: boolean
  code?: string
  message?: string
  index?: number
  item_id?: number
  receipt_no?: string | null
  existing_receipt_no?: string
  contract_code: string
  buyer?: string
  requested_kg?: number
  allocated_kg?: number
  actual_signable_kg?: number
  shortage_kg?: number
  signed_kg?: number
  shipped_kg?: number
  status?: string
  stage?: string
}

export interface ConfirmBundle {
  ok: boolean
  message: string
  id: number
  batch_code: string
  client_ref: string | null
  operator: string
  note: string
  created_at: string
  item_count: number
  ok_count: number
  partial_count: number
  fail_count: number
  items: AllocItem[]
  results: ItemResult[]
  replayed?: boolean
}

export interface LoadingCheckTarget {
  contract_code: string
  batch_code: string
  receipt_no: string | null
  item_id: number
  ownership: 'reserved' | 'returned' | 'failed' | 'none' | string
  requested_kg: number
  allocated_kg: number
  live_kg: number
  signed_kg: number
  shipped_kg: number
  signable_remaining_kg: number
  shippable_kg: number
  released_kg: number
  rescheduled_kg: number
  stage: string
  verdict: string
}

export interface LoadingCheck {
  ok: boolean
  message?: string
  batch: BatchBalance
  contract: { code: string; buyer?: string; gap_kg?: number; next_steps?: string[] }
  targets: LoadingCheckTarget[]
}

export interface ActionResponse {
  ok: boolean
  message: string
  replayed?: boolean
  reissued?: boolean
  [key: string]: unknown
}

export interface BatchFormRow {
  contract_code: string
  kg: string
}

async function postJson<T>(path: string, body?: unknown): Promise<T> {
  const response = await request(path, {
    method: 'POST',
    body: JSON.stringify(body ?? {}),
  })
  if (!response.ok) {
    throw new Error(`接口返回 ${response.status}，操作未完成`)
  }
  return (await response.json()) as T
}

const receiptPath = (receiptNo: string, action: string) =>
  `/api/allocation/receipts/${encodeURIComponent(receiptNo)}/${action}`

export const allocationApi = {
  state: () => fetchJson<AllocState>('/api/allocation/state'),

  loadingCheck: (batchCode: string, contractCode: string) =>
    fetchJson<LoadingCheck>(
      `/api/allocation/loading-check?batch_code=${encodeURIComponent(batchCode)}` +
        `&contract_code=${encodeURIComponent(contractCode)}`,
    ),

  confirmBatch: (payload: {
    batch_code: string
    client_ref?: string
    operator?: string
    note?: string
    items: Array<{ contract_code: string; requested_kg: number | string; buyer?: string }>
  }) => postJson<ConfirmBundle>('/api/allocation/batch-confirm', payload),

  signReceipt: (
    receiptNo: string,
    body: { kg?: number | string; proof_no?: string; signer?: string; buyer?: string; contract_code?: string },
  ) => postJson<ActionResponse>(receiptPath(receiptNo, 'sign'), body),

  resendReceipt: (receiptNo: string) =>
    postJson<ActionResponse>(receiptPath(receiptNo, 'resend'), {}),

  resendSubmission: (submissionId: number) =>
    postJson<ActionResponse>(`/api/allocation/submissions/${submissionId}/resend`, {}),

  createShipment: (body: {
    receipt_no?: string
    item_id?: number
    kg?: number | string
    truck_no?: string
    driver?: string
    operator?: string
    proof_no?: string
    ship_no?: string
  }) => postJson<ActionResponse>('/api/allocation/shipments', body),

  releaseItem: (itemId: number, body: { kg?: number | string; reason?: string; operator?: string }) =>
    postJson<ActionResponse>(`/api/allocation/items/${itemId}/release`, body),

  rescheduleContract: (
    code: string,
    body: {
      batch_code?: string
      kg?: number | string
      target_batch?: string
      target_date?: string
      reason?: string
      operator?: string
    },
  ) => postJson<ActionResponse>(`/api/allocation/contracts/${encodeURIComponent(code)}/reschedule`, body),

  loadScenario: () => postJson<ActionResponse>('/api/allocation/scenario/load', {}),

  reset: () => postJson<AllocState>('/api/allocation/admin/reset', {}),
}
