/**
 * The HTTP contract, mirrored from `src/incident_engine/schemas.py`.
 *
 * These are hand-written rather than generated so the frontend declares exactly
 * what it consumes. `npm run test` includes a drift check that fetches the live
 * OpenAPI document and fails if a path this client calls has disappeared.
 */

export type MonitorStatus = "up" | "down" | "degraded" | "unknown";
export type IncidentStatus = "investigating" | "identified" | "monitoring" | "resolved";
export type IncidentSeverity = "minor" | "major" | "critical";
export type ChannelKind = "slack" | "discord" | "webhook" | "email";
export type Bucket = "raw" | "1m" | "5m" | "1h" | "1d";

export interface PublicMonitorStatus {
  id: string;
  name: string;
  url: string;
  status: MonitorStatus;
  uptime_90d_pct: number | null;
  last_check_at: string | null;
}

export interface PublicIncident {
  id: string;
  title: string;
  severity: IncidentSeverity;
  status: IncidentStatus;
  impact: string | null;
  opened_at: string;
  resolved_at: string | null;
  monitor_name: string | null;
}

export interface PublicStatus {
  generated_at: string;
  overall_status: MonitorStatus;
  monitors: PublicMonitorStatus[];
  active_incidents: PublicIncident[];
}

export interface PublicIncidentUpdate {
  id: number;
  status: IncidentStatus;
  body: string;
  created_at: string;
}

export interface PublicIncidentDetail extends PublicIncident {
  updates: PublicIncidentUpdate[];
}

export interface PublicUptimeDay {
  date: string;
  total: number;
  ok_count: number;
  /** Null means "no samples that day", which is not the same as 100%. */
  uptime_pct: number | null;
}

export interface PublicUptime {
  monitor_id: string;
  days: number;
  window_start: string;
  window_end: string;
  uptime_pct: number | null;
  series: PublicUptimeDay[];
}

export interface MonitorState {
  monitor_id: string;
  current_status: MonitorStatus;
  consecutive_failures: number;
  consecutive_successes: number;
  last_check_at: string | null;
  next_run_at: string;
  updated_at: string;
}

export interface Monitor {
  id: string;
  org_id: string | null;
  name: string;
  url: string;
  method: string;
  headers: Record<string, unknown>;
  expected_status: number;
  interval_seconds: number;
  timeout_ms: number;
  consecutive_failures_to_open: number;
  consecutive_successes_to_close: number;
  min_dwell_seconds: number;
  quorum_required: number;
  is_public: boolean;
  is_active: boolean;
  created_at: string;
  updated_at: string;
  deleted_at: string | null;
}

export interface MonitorWithState extends Monitor {
  state: MonitorState;
}

export interface MonitorCreateInput {
  name: string;
  url: string;
  method?: string;
  headers?: Record<string, string>;
  expected_status?: number;
  interval_seconds?: number;
  timeout_ms?: number;
  consecutive_failures_to_open?: number;
  consecutive_successes_to_close?: number;
  min_dwell_seconds?: number;
  quorum_required?: number;
  is_public?: boolean;
  is_active?: boolean;
}

export type MonitorUpdateInput = Partial<MonitorCreateInput>;

export interface SeriesPoint {
  ts: string;
  total: number;
  ok_count: number;
  uptime_pct: number;
  avg_latency_ms: number | null;
}

export interface SeriesSummary {
  total: number;
  ok_count: number;
  uptime_pct: number;
  avg_latency_ms: number | null;
}

export interface Series {
  monitor_id: string;
  bucket: Bucket;
  window_start: string;
  window_end: string;
  points: SeriesPoint[];
  summary: SeriesSummary;
}

export interface Incident {
  id: string;
  org_id: string | null;
  monitor_id: string | null;
  title: string;
  severity: IncidentSeverity;
  status: IncidentStatus;
  impact: string | null;
  is_public: boolean;
  is_flapping: boolean;
  opened_at: string;
  acknowledged_at: string | null;
  resolved_at: string | null;
  created_by: string;
  created_at: string;
  updated_at: string;
}

export interface IncidentUpdate {
  id: number;
  incident_id: string;
  status: IncidentStatus;
  body: string;
  author: string;
  is_public: boolean;
  created_at: string;
}

export interface IncidentWithUpdates extends Incident {
  updates: IncidentUpdate[];
  /** Deploys that caused this incident, or landed while it was open. */
  deploys: Deploy[];
}

export type DeployStatus = "started" | "succeeded" | "failed" | "cancelled";

export interface Deploy {
  id: string;
  repo: string;
  service: string;
  environment: string;
  sha: string;
  ref: string | null;
  status: DeployStatus;
  actor: string | null;
  workflow: string | null;
  run_id: string;
  run_url: string | null;
  monitor_id: string | null;
  incident_id: string | null;
  started_at: string | null;
  finished_at: string | null;
  duration_seconds: number | null;
  created_at: string;
}

export interface IncidentCreateInput {
  title: string;
  severity?: IncidentSeverity;
  status?: IncidentStatus;
  impact?: string | null;
  monitor_id?: string | null;
  is_public?: boolean;
  body?: string;
}

export interface AlertChannel {
  id: string;
  name: string;
  kind: ChannelKind;
  is_active: boolean;
  created_at: string;
}

export interface AlertChannelCreateInput {
  name: string;
  kind: ChannelKind;
  config: Record<string, unknown>;
}

export interface EscalationStep {
  id: number;
  step_index: number;
  delay_seconds: number;
  channel_id: string;
}

export interface EscalationPolicy {
  id: string;
  name: string;
  monitor_id: string | null;
  is_active: boolean;
  steps: EscalationStep[];
}

export interface EscalationPolicyCreateInput {
  name: string;
  monitor_id?: string | null;
  steps: { channel_id: string; delay_seconds: number }[];
}

export interface AlertDelivery {
  id: number;
  incident_id: string;
  channel_id: string;
  step_index: number;
  status: string;
  attempts: number;
  due_at: string;
  sent_at: string | null;
  last_error: string | null;
}

/** One frame from the public SSE stream or the war-room WebSocket. */
export interface StreamEvent {
  seq: number;
  type: "IncidentOpened" | "IncidentUpdated" | "IncidentAcknowledged" | "IncidentResolved" | string;
  data: Record<string, unknown>;
}