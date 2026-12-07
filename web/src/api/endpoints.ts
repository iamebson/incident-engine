/** One function per endpoint. Pages import from here, never from `client` directly. */

import { request } from "./client";
import type {
  AlertChannel,
  AlertChannelCreateInput,
  AlertDelivery,
  Bucket,
  Deploy,
  EscalationPolicy,
  EscalationPolicyCreateInput,
  Incident,
  IncidentCreateInput,
  IncidentSeverity,
  IncidentStatus,
  IncidentWithUpdates,
  MonitorCreateInput,
  MonitorUpdateInput,
  MonitorWithState,
  PublicIncidentDetail,
  PublicStatus,
  PublicUptime,
  Series,
} from "./types";

function query(params: Record<string, string | number | boolean | undefined>): string {
  const search = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) {
    if (value !== undefined) search.set(key, String(value));
  }
  const encoded = search.toString();
  return encoded ? `?${encoded}` : "";
}

// ── public (no key) ────────────────────────────────────────────────────────

export const publicApi = {
  status: () => request<PublicStatus>("/api/v1/public/status"),

  incidents: (days = 90, limit = 50) =>
    request<PublicIncidentDetail[]>(`/api/v1/public/incidents${query({ days, limit })}`),

  uptime: (monitorId: string, days = 90) =>
    request<PublicUptime>(`/api/v1/public/monitors/${monitorId}/uptime${query({ days })}`),
};

// ── monitors ───────────────────────────────────────────────────────────────

export const monitorsApi = {
  list: () => request<MonitorWithState[]>("/api/v1/monitors", { auth: true }),

  get: (id: string) => request<MonitorWithState>(`/api/v1/monitors/${id}`, { auth: true }),

  create: (input: MonitorCreateInput) =>
    request<MonitorWithState>("/api/v1/monitors", {
      method: "POST",
      body: input,
      auth: true,
    }),

  update: (id: string, input: MonitorUpdateInput) =>
    request<MonitorWithState>(`/api/v1/monitors/${id}`, {
      method: "PATCH",
      body: input,
      auth: true,
    }),

  remove: (id: string) =>
    request<void>(`/api/v1/monitors/${id}`, { method: "DELETE", auth: true }),

  series: (id: string, bucket: Bucket, hours: number) =>
    request<Series>(`/api/v1/monitors/${id}/series${query({ bucket, hours })}`, { auth: true }),
};

// ── incidents ──────────────────────────────────────────────────────────────

export const incidentsApi = {
  list: (params: { activeOnly?: boolean; limit?: number; monitorId?: string } = {}) =>
    request<Incident[]>(
      `/api/v1/incidents${query({
        active_only: params.activeOnly ?? false,
        limit: params.limit ?? 50,
        monitor_id: params.monitorId,
      })}`,
      { auth: true },
    ),

  get: (id: string) => request<IncidentWithUpdates>(`/api/v1/incidents/${id}`, { auth: true }),

  create: (input: IncidentCreateInput) =>
    request<IncidentWithUpdates>("/api/v1/incidents", {
      method: "POST",
      body: input,
      auth: true,
    }),

  /** Post a timeline update. `status` doubles as the incident's new status. */
  update: (id: string, input: { status: IncidentStatus; body: string; is_public?: boolean }) =>
    request<IncidentWithUpdates>(`/api/v1/incidents/${id}/updates`, {
      method: "POST",
      body: input,
      auth: true,
    }),

  acknowledge: (id: string) =>
    request<Incident>(`/api/v1/incidents/${id}/acknowledge`, { method: "POST", auth: true }),

  resolve: (id: string) =>
    request<Incident>(`/api/v1/incidents/${id}/resolve`, { method: "POST", auth: true }),
};

// ── alerting ───────────────────────────────────────────────────────────────

export const alertsApi = {
  channels: () => request<AlertChannel[]>("/api/v1/alert-channels", { auth: true }),

  createChannel: (input: AlertChannelCreateInput) =>
    request<AlertChannel>("/api/v1/alert-channels", {
      method: "POST",
      body: input,
      auth: true,
    }),

  deleteChannel: (id: string) =>
    request<void>(`/api/v1/alert-channels/${id}`, { method: "DELETE", auth: true }),

  policies: () => request<EscalationPolicy[]>("/api/v1/escalation-policies", { auth: true }),

  createPolicy: (input: EscalationPolicyCreateInput) =>
    request<EscalationPolicy>("/api/v1/escalation-policies", {
      method: "POST",
      body: input,
      auth: true,
    }),

  deliveries: (params: { incidentId?: string; limit?: number } = {}) =>
    request<AlertDelivery[]>(
      `/api/v1/alert-deliveries${query({
        incident_id: params.incidentId,
        limit: params.limit ?? 50,
      })}`,
      { auth: true },
    ),
};

// ── deploys ────────────────────────────────────────────────────────────────

export const deploysApi = {
  list: (params: { service?: string; environment?: string; incidentId?: string; limit?: number } = {}) =>
    request<Deploy[]>(
      `/api/v1/deploys${query({
        service: params.service,
        environment: params.environment,
        incident_id: params.incidentId,
        limit: params.limit ?? 50,
      })}`,
      { auth: true },
    ),
};

export const SEVERITIES: IncidentSeverity[] = ["minor", "major", "critical"];

/** Same-origin stream paths, shared by the hooks and the tests. */
export const endpoints = {
  publicStream: "/api/v1/public/stream",
  warRoom: (apiKey: string) => `/api/v1/ws?api_key=${encodeURIComponent(apiKey)}`,
};