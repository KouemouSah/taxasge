export type InspectionStatus =
  | 'in_progress'
  | 'completed'
  | 'mise_en_demeure'
  | 'seal_proposed'
  | 'seal_approved'
  | 'seal_rejected'
  | 'cancelled'

export type InspectionResult = 'conforme' | 'non_conforme' | 'pending'

export type SealReason =
  | 'non_paiement_apres_med'
  | 'activite_non_autorisee'
  | 'fraude_fiscale'
  | 'faux_documents'
  | 'refus_controle'
  | 'non_conformite_grave'
  | 'decision_judiciaire'
  | 'ordre_ministeriel'

/** One stored evidence file (M3, append-only ledger). */
export interface EvidenceItem {
  id: string
  kind: 'photo' | 'signature'
  sha256: string
  original_sha256: string
  mime_type: string
  size_bytes: number
  width: number | null
  height: number | null
  exif_taken_at: string | null
  exif_latitude: number | null
  exif_longitude: number | null
  exif_distance_m: number | null
  device_captured_at: string | null
  server_received_at: string
  url: string | null
}

/** Off-site inspection awaiting (or past) supervisor review (M3). */
export interface OffSiteInspection {
  id: string
  inspection_date: string
  status: string
  result: string | null
  distance_m: number | null
  gps_accuracy: number | null
  gps_received_at: string | null
  off_site_reviewed_at: string | null
  off_site_review_note: string | null
  company_id: string
  company_name: string | null
  company_nif: string | null
  agent_name: string | null
  site_name: string | null
}

/** Mission template form referential served by the backend. */
export interface MissionTemplateOptions {
  recurrences: string[]
  days_of_week: number[]
  day_of_month: { min: number; max: number }
  needs_day_of_week: string[]
  needs_day_of_month: string[]
  needs_anchor_date: string[]
}

export interface Inspection {
  id: string
  agent_id: string
  agent_profile_id: string
  entity_id: string
  entity_location_id: string
  license_id: string
  company_id: string
  inspection_date: string
  status: InspectionStatus
  result?: InspectionResult

  activity_conforme?: boolean
  activity_declared?: string
  activity_observed?: string

  unpaid_obligations_count: number
  unpaid_obligations_amount: number
  total_obligations_count: number

  photos: string[]
  gps_latitude?: number
  gps_longitude?: number
  gps_accuracy?: number
  notes?: string

  mise_en_demeure_issued: boolean
  mise_en_demeure_deadline?: string
  mise_en_demeure_obligations?: string[]

  seal_applied: boolean
  seal_reason?: SealReason
  seal_notes?: string
  seal_photo?: string
  seal_proposed_at?: string
  seal_approved_by?: string
  seal_approved_at?: string
  seal_rejection_reason?: string
  /** Seal lifted by a supervisor (M2): licence back to its previous status */
  seal_lifted_at?: string | null
  seal_lift_reason?: string | null

  cancelled_at?: string | null
  cancellation_reason?: string | null
  /** Left open past the deadline, flagged to supervisors by the daily job */
  stale_flagged_at?: string | null
  /** SHA-256 signature evidence (hash of signature + signer + server time) */
  signature_hash?: string | null
  signature_signed_at?: string | null
  /** M3: SHA-256 of the stored signature file */
  signature_sha256?: string | null
  /** M3: device fix time / server reception time of the GPS position */
  gps_captured_at?: string | null
  gps_received_at?: string | null
  /** M3: distance to the company's recorded position (m) */
  distance_m?: number | null
  /** M3: farther than FIELD_OFFSITE_DISTANCE_M — flagged, never blocked */
  off_site?: boolean
  off_site_reviewed_at?: string | null
  off_site_review_note?: string | null
  /** M3: append-only evidence ledger */
  evidence?: EvidenceItem[]

  payment_collected: boolean
  payment_id?: string
  payment_receipt_number?: string
  payment_amount?: number

  created_at: string
  updated_at: string

  company_name?: string
  company_nif?: string
  agent_name?: string
  entity_code?: string
}

/** GET /inspections/missions/mine — one mission of the calling agent */
export interface MyMission {
  mission_id: string
  title: string
  mission_date: string
  is_today: boolean
  status: 'planned' | 'in_progress' | 'completed' | 'cancelled'
  notes: string | null
  site_name: string | null
  supervisor_name: string | null
  my_status: 'assigned' | 'active' | 'completed' | 'absent'
  zones: { id: string; name: string | null }[]
  my_target: number
  my_done: number
  my_open: number
  team_done: number
  team_target: number
  team: { agent_id: string; name: string | null; status: string }[]
  usable_today: boolean
}

/** 409 MISSION_OPEN_INSPECTIONS payload item */
export interface OpenMissionInspection {
  inspection_id: string
  agent_id: string
  agent_name: string | null
  company_name: string | null
  inspection_date: string
}

export interface MissionCompleteWarnings {
  pending_field_cash: { payment_id: string; amount: number }[]
  pending_field_cash_amount: number
  forced_with_open_inspections: string[]
}

export interface InspectionListItem {
  id: string
  agent_id: string
  inspection_date: string
  status: InspectionStatus
  result?: InspectionResult
  company_name?: string
  company_nif?: string
  unpaid_obligations_count: number
  unpaid_obligations_amount: number
  seal_applied: boolean
  mise_en_demeure_issued: boolean
  payment_collected: boolean
  payment_amount?: number
  agent_name?: string
  entity_code?: string
  created_at: string
}

export interface InspectionListResponse {
  items: InspectionListItem[]
  total: number
  page: number
  page_size: number
}

export interface InspectionStats {
  total: number
  conforme: number
  non_conforme: number
  mise_en_demeure: number
  seals_proposed: number
  seals_approved: number
  payments_collected: number
  total_collected_amount: number
  avg_duration_minutes?: number
}

export interface PendingSeal {
  id: string
  inspection_date: string
  company_name?: string
  company_nif?: string
  seal_reason?: string
  seal_notes?: string
  seal_photo?: string
  seal_proposed_at?: string
  agent_name?: string
  photos: string[]
  gps_latitude?: number
  gps_longitude?: number
  unpaid_obligations_amount: number
  unpaid_obligations_count: number
}

export interface SupervisorDashboard {
  today: InspectionStats
  week: InspectionStats
  pending_seals: PendingSeal[]
  overdue_med: number
  unreconciled_cash_amount: number
  unreconciled_cash_count: number
  recent_inspections: InspectionListItem[]
}

export interface ReconciliationItem {
  id: string
  inspection_date: string
  company_name?: string
  company_nif?: string
  payment_amount?: number
  payment_receipt_number?: string
  created_at: string
}

export interface ReconciliationResponse {
  items: ReconciliationItem[]
  total_amount: number
  total_count: number
}

export interface LicenseObligation {
  id: string
  fee_type: string
  amount: number
  penalty_amount: number
  /** Still owed (amount + penalty − already paid): what a collection must receive. */
  amount_due?: number
  due_date?: string
  status: string
  service_name?: string
  ministry_name?: string
  /** Server flag: outside this agent's entity scope (cannot collect / notify) */
  agent_restricted?: boolean
}

export interface LicenseVerification {
  license_id: string
  company_id: string
  company_name?: string
  company_nif?: string
  company_registration_number?: string
  forma_juridica?: string
  commerce_type?: string
  zone_code?: string
  city_name?: string
  fiscal_year: number
  license_status: string
  total_amount: number
  amount_paid: number
  compliance_score?: number
  obligations: LicenseObligation[]
  previous_inspections: InspectionListItem[]
  active_mise_en_demeure?: Record<string, unknown>
  seal_history: Record<string, unknown>[]
}

// ============================================================
// MISSIONS
// ============================================================

export type MissionStatus = 'planned' | 'in_progress' | 'completed' | 'cancelled'
export type MissionAgentStatus = 'assigned' | 'active' | 'completed' | 'absent'

export interface MissionAgent {
  id: string
  mission_id: string
  agent_id: string
  agent_profile_id: string
  agent_name: string
  assigned_zones?: string[]
  target_inspections: number
  actual_inspections: number
  status: MissionAgentStatus
  progress_pct: number
  working_days?: number[]
  availability_status: string
  notes?: string
  created_at: string
}

export interface Mission {
  id: string
  entity_id: string
  entity_location_id: string
  supervisor_id: string
  mission_date: string
  title?: string
  notes?: string
  zone_ids?: string[]
  status: MissionStatus
  entity_code: string
  location_name: string
  supervisor_name: string
  agents: MissionAgent[]
  agents_count: number
  total_inspections: number
  total_target: number
  started_at?: string
  completed_at?: string
  created_at: string
  updated_at: string
}

export interface MissionListItem {
  id: string
  mission_date: string
  title?: string
  status: MissionStatus
  agents_count: number
  inspections_done: number
  inspections_target: number
  entity_code: string
  location_name: string
  created_at: string
}

export interface MissionListResponse {
  items: MissionListItem[]
  total: number
}

export interface ZoneSuggestion {
  zone_id: string
  zone_code: string
  zone_name: string
  zone_tier: string
  days_since_last_inspection: number | null
  pending_obligations_count: number
  suggested_priority: 'high' | 'medium' | 'low'
  /** M7: risk-based ranking of the zone's licences. */
  risk_total?: number
  high_risk_count?: number
  licences_count?: number
}

export interface AgentAvailability {
  agent_id: string
  agent_profile_id: string
  agent_name: string
  is_available: boolean
  current_mission?: string
  working_days?: number[]
  /** 'available' | 'absent' | 'off_day' (M7: absences and working days). */
  availability_status: string
  absence_reason?: string | null
  is_working_day?: boolean
}

// ============================================================
// ANALYTICS
// ============================================================

export interface AgentPerformanceItem {
  agent_id: string
  agent_name: string
  entity_code: string
  inspections_total: number
  conforme: number
  non_conforme: number
  conformity_rate: number
  collections_count: number
  collected_amount: number
  med_count: number
  seal_count: number
  avg_duration_minutes?: number
  zones_covered: number
  days_active: number
}

export interface AgentPerformanceResponse {
  items: AgentPerformanceItem[]
  total: number
  period_start: string
  period_end: string
}

export interface AgentDetailResponse extends AgentPerformanceItem {
  recent_inspections: Array<{
    id: string
    inspection_date: string
    company_name: string
    company_nif: string
    result: string
    status: string
    payment_amount?: number
  }>
  zone_breakdown: Array<{
    zone_code: string
    zone_name: string
    inspections: number
    conforme: number
    collected_amount: number
  }>
  weekly_trend: Array<{
    week_start: string
    inspections: number
    conforme: number
    non_conforme: number
    collected_amount: number
  }>
}

export interface ZoneAnalyticsItem {
  zone_id?: string
  zone_code: string
  zone_name: string
  zone_tier: string
  inspections: number
  conforme: number
  non_conforme: number
  conformity_rate: number
  collections: number
  collected_amount: number
  med_count: number
  seal_count: number
  agents_active: number
  avg_duration_minutes?: number
  days_since_last_inspection?: number
  coverage_status: 'ok' | 'warning' | 'critical'
}

export interface ZoneAnalyticsResponse {
  items: ZoneAnalyticsItem[]
  total_zones: number
  covered_zones: number
  stale_zones: number
}

export interface TrendPoint {
  period: string
  period_start: string
  inspections: number
  conforme: number
  non_conforme: number
  conformity_rate: number
  collections: number
  collected_amount: number
  med_count: number
  seal_count: number
}

export interface TrendResponse {
  data: TrendPoint[]
  granularity: string
  date_from: string
  date_to: string
}

export interface CompareItem {
  label: string
  inspections: number
  conforme: number
  non_conforme: number
  conformity_rate: number
  collections: number
  collected_amount: number
  med_count: number
  seal_count: number
}

export interface CompareResponse {
  compare_type: string
  items: CompareItem[]
  date_from: string
  date_to: string
}

export interface PriorityZoneItem {
  zone_id?: string
  zone_code: string
  zone_name: string
  zone_tier: string
  days_since_last_inspection: number
  pending_obligations: number
  pending_amount: number
  priority_score: number
  recommended_agents: number
}

export interface PriorityZonesResponse {
  items: PriorityZoneItem[]
  total: number
}

// ============================================================
// FILTER PRESETS
// ============================================================

export interface FilterPreset {
  id: string
  user_id: string
  preset_name: string
  table_key: string
  filters: Record<string, unknown>
  column_visibility?: Record<string, boolean>
  sort_config?: { column: string; direction: 'asc' | 'desc' }
  is_default: boolean
  created_at: string
  updated_at: string
}

export interface FilterPresetListResponse {
  items: FilterPreset[]
  total: number
}

// ============================================================
// FIELD PAYMENT (for reconciliation table)
// ============================================================

export interface FieldPayment {
  id: string
  payment_reference: string
  total_amount: number
  agent_name: string
  company_name?: string
  company_nif?: string
  entity_code: string
  fee_type?: string
  inspection_date?: string
  created_at: string
}

// ============================================================
// LIVE STATUS (Phase 8 — Real-Time View)
// ============================================================

export type AgentOnlineStatus = 'active' | 'idle' | 'offline'

export interface AgentLiveStatus {
  agent_id: string
  agent_profile_id: string
  agent_name: string
  status: AgentOnlineStatus
  last_activity_at?: string
  minutes_since_activity?: number
  inspections_today: number
  cash_collected_today: number
  current_inspection_id?: string
  last_gps_latitude?: number
  last_gps_longitude?: number
}

export interface LiveStatusCounters {
  active_agents: number
  idle_agents: number
  offline_agents: number
  total_agents: number
  inspections_today: number
  inspections_in_progress: number
  cash_collected_today: number
  cash_pending_reconciliation: number
}

export interface LiveStatusResponse {
  agents: AgentLiveStatus[]
  counters: LiveStatusCounters
  cached_at?: string
}

// ============================================================
// MISSION ANALYTICS
// ============================================================

export interface MissionAnalyticsSummary {
  total_missions: number
  completed: number
  cancelled: number
  in_progress: number
  planned: number
  completion_rate: number
  avg_duration_hours: number
  total_inspections_actual: number
  total_inspections_target: number
  target_achievement_rate: number
  conformity_rate: number
  total_collected: number
}

export interface MissionTrendPoint {
  week: string
  missions: number
  inspections: number
  conformity: number | null
}

export interface MissionTopAgent {
  agent_name: string
  missions_count: number
  inspections: number
  avg_target_pct: number | null
}

export interface MissionStaleZone {
  zone_code: string
  zone_name: string | null
  days_since: number | null
  pending_count: number
}

export interface MissionDeltas {
  missions: number
  completion: number
  inspections: number
  collected: number
}

export interface MissionStatusBreakdown {
  planned: number
  in_progress: number
  completed: number
  cancelled: number
}

export interface AgentZoneCell {
  agent_name: string
  zone_code: string
  inspections: number
}

export interface ZoneConformity {
  zone_code: string
  zone_name: string | null
  total: number
  conforme: number
  non_conforme: number
  conformity_rate: number | null
}

export interface MissionAnalyticsResponse {
  period: { date_from: string; date_to: string }
  summary: MissionAnalyticsSummary
  trends: MissionTrendPoint[]
  top_agents: MissionTopAgent[]
  stale_zones: MissionStaleZone[]
  deltas: MissionDeltas
  status_breakdown: MissionStatusBreakdown
  agent_zone_matrix: AgentZoneCell[]
  zone_conformity: ZoneConformity[]
}

// ============================================================
// MISSION TEMPLATES
// ============================================================

export interface MissionTemplate {
  id: string
  name: string
  recurrence: 'daily' | 'weekly' | 'biweekly' | 'monthly'
  day_of_week: number | null
  day_of_month: number | null
  /** Biweekly: the cycle counts from this week (M7). */
  anchor_date?: string | null
  zone_ids: string[] | null
  default_agent_ids: string[] | null
  target_inspections_per_agent: number
  notes: string | null
  is_active: boolean
  last_created_at: string | null
  last_created_mission_id: string | null
  created_by_name?: string
  created_at: string
}

// ============================================================
// FIELD CONTROL PLANNING (M7)
// ============================================================

export type RiskLevel = 'high' | 'medium' | 'low'

export interface RiskReason {
  code: string
  points: number
  value?: number | string
}

export interface PlanItem {
  id: string
  license_id: string
  company_id: string
  company_name: string
  address: string | null
  city_name: string | null
  zone_code: string | null
  license_status: string
  agent_id: string | null
  agent_name: string | null
  planned_date: string | null
  planned_order: number
  risk_score: number
  risk_level: RiskLevel
  risk_reasons: RiskReason[]
  carried_over: boolean
  added_manually: boolean
  removed: boolean
}

export interface PlanAgent {
  agent_id: string
  agent_name: string
  working_days: number[]
  absent_days: string[]
  busy_days: string[]
}

export interface PlanDraft {
  id: string
  entity_location_id: string
  site_name: string | null
  week_start: string
  days: string[]
  status: 'draft' | 'approved' | 'discarded'
  generated_by: 'job' | 'user' | 'assistant'
  summary: {
    candidates?: number
    capacity?: number
    selected?: number
    carried?: number
    unassigned?: number
    agents?: number
    missions?: number
  }
  approved_at: string | null
  updated_at: string | null
  agents: PlanAgent[]
  items: PlanItem[]
  missions: { id: string; mission_date: string; status: string }[]
}

export interface CoverageGap {
  license_id: string
  company_name: string
  city_name: string | null
  zone_code: string | null
  risk_score: number
  risk_level: RiskLevel
  risk_reasons: RiskReason[]
  last_inspection_date: string | null
}

export interface CoverageResponse {
  site: { id: string; name: string; entity_code: string }
  coverage_days: number
  licences_total: number
  licences_covered: number
  licences_never_inspected: number
  coverage_rate: number
  high_risk: number
  by_city: { city: string; total: number; covered: number; high_risk: number }[]
  gaps: CoverageGap[]
}

export interface AgentAbsence {
  id: string
  agent_id: string
  agent_name: string
  date_from: string
  date_to: string
  reason: string
  notes: string | null
}

export interface AbsenceListResponse {
  items: AgentAbsence[]
  total: number
  reasons: string[]
}

// ============================================================
// FIELD CONTROL STATISTICS (M6) — mirrors models/analytics.py
// ============================================================

export interface FieldInspectionAggregate {
  inspections: number
  conforme: number
  non_conforme: number
  in_progress: number
  med_issued: number
  med_settled: number
  seals_proposed: number
  seals_applied: number
  off_site: number
  off_site_unreviewed: number
  photo_required: number
  photo_ok: number
  collections: number
  collected_amount: number
}

export interface FieldKpis {
  off_site_rate: number
  evidence_coverage: number
  med_conversion_rate: number
  seal_rate: number
  non_conformity_rate: number
}

export interface TargetSummary {
  total: number
  due: number
  visited: number
  missed: number
  pending: number
  completion_rate: number
}

export interface FieldCashSummary {
  sessions: number
  payments: number
  expected_cash: number
  booked_cash: number
  unremitted: number
  with_variance: number
  avg_remittance_hours: number | null
  max_remittance_hours: number | null
}

export interface AgentFieldStats extends FieldInspectionAggregate {
  agent_id: string
  agent_name: string | null
  agent_status: string | null
  target_inspections: number | null
  targets: TargetSummary
  kpis: FieldKpis
}

export interface SiteFieldStats extends FieldInspectionAggregate {
  entity_location_id: string | null
  site_name: string | null
  kpis: FieldKpis
}

export interface FieldStatsResponse {
  period: { date_from: string; date_to: string }
  entity_location_id: string | null
  summary: FieldInspectionAggregate
  kpis: FieldKpis
  missions: { total: number; completed: number; cancelled: number; open: number }
  targets: TargetSummary
  field_cash: FieldCashSummary
  coverage: {
    coverage_days: number
    licences_total: number
    licences_covered: number
    licences_never_inspected: number
    coverage_rate: number
    high_risk: number
  } | null
  agents: AgentFieldStats[]
  agents_total: number
  page: number
  page_size: number
  sites: SiteFieldStats[]
}

export interface MissionFieldStatsResponse {
  mission_id: string
  mission_date: string | null
  status: string | null
  site_name: string | null
  summary: FieldInspectionAggregate
  kpis: FieldKpis
  targets: TargetSummary
  agents: AgentFieldStats[]
  field_cash: FieldCashSummary
  generated_at: string
}
