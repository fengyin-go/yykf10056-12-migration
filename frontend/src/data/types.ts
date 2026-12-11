/** 工作台的记录、分页结果与操作回执。 */

export type EntryRow = {
  id: number
  status: string
  pending: boolean
  abnormal: boolean
  [field: string]: string | number | boolean
}

export type ModuleMeta = {
  key: string
  name: string
  entity: string
  desc: string
  fields: string[]
  statuses: string[]
  actions: string[]
  actionTargets: Record<string, string>
  hold?: { action: string; source: string; match_field: string; source_status: string; message: string } | null
  metrics: string[]
}

export type PageResult = {
  items: EntryRow[]
  total: number
  page: number
  size: number
}

export type ActionResult = {
  ok: boolean
  message: string
  entry?: EntryRow | null
  /** 迁移切换窗口内不能立即受理时：请求转入待办 */
  queued?: boolean
  waiting?: boolean
  todo_id?: number | null
}

/** 迁移切换核对联：单本台账的迁移进度与可办理说明 */
export type MigrationLedger = {
  module: string
  ledger: string
  state: string
  storage: string
  open_for_business: boolean
  accepts_new_immediately: boolean
  source_count: number
  migrated_count: number
  verified: boolean
  waiting_todos: { id: number; kind: string; created_at: string }[]
  failed_todos: { id: number; kind: string; note: string }[]
  drained_count: number
  release_count: number | null
  usage_note: string
  note: string
  updated_at: string
}

export type MigrationChecklist = {
  title: string
  generated_at: string
  ledgers: MigrationLedger[]
  message: string
}

export type OverviewResult = {
  cards: { label: string; value: number }[]
  modules: { name: string; created: number; pending: number; abnormal: number }[]
}
