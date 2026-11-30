/** Presentation helpers. Pure, deterministic, and tested — no locale dependence. */

import type { IncidentSeverity, IncidentStatus, MonitorStatus } from "../api/types";

export const STATUS_LABEL: Record<MonitorStatus, string> = {
  up: "Operational",
  degraded: "Degraded performance",
  down: "Major outage",
  unknown: "Unknown",
};

export type Tone = "ok" | "warn" | "bad" | "neutral";

export const STATUS_TONE: Record<MonitorStatus, Tone> = {
  up: "ok",
  degraded: "warn",
  down: "bad",
  unknown: "neutral",
};

/** Higher is worse. Used to fold many component statuses into one headline. */
const STATUS_RANK: Record<MonitorStatus, number> = {
  up: 0,
  unknown: 1,
  degraded: 2,
  down: 3,
};

export function worstStatus(statuses: readonly MonitorStatus[]): MonitorStatus {
  let worst: MonitorStatus = "up";
  for (const status of statuses) {
    if (STATUS_RANK[status] > STATUS_RANK[worst]) worst = status;
  }
  return statuses.length === 0 ? "unknown" : worst;
}

export const SEVERITY_LABEL: Record<IncidentSeverity, string> = {
  minor: "Minor",
  major: "Major",
  critical: "Critical",
};

/** Severity -> badge tone. A critical and a major are both "bad" to a reader. */
export const SEVERITY_TONE: Record<IncidentSeverity, Tone> = {
  minor: "warn",
  major: "bad",
  critical: "bad",
};

const SEVERITY_RANK: Record<IncidentSeverity, number> = { minor: 1, major: 2, critical: 3 };

export function severityRank(severity: IncidentSeverity): number {
  return SEVERITY_RANK[severity];
}

export const INCIDENT_STATUS_LABEL: Record<IncidentStatus, string> = {
  investigating: "Investigating",
  identified: "Identified",
  monitoring: "Monitoring",
  resolved: "Resolved",
};

/** "45s", "12m", "3h 20m", "4d" — deliberately coarse after an hour. */
export function formatDuration(totalSeconds: number): string {
  if (!Number.isFinite(totalSeconds) || totalSeconds < 0) return "—";
  const seconds = Math.floor(totalSeconds);
  if (seconds < 60) return `${seconds}s`;
  const minutes = Math.floor(seconds / 60);
  if (minutes < 60) return `${minutes}m`;
  const hours = Math.floor(minutes / 60);
  if (hours < 24) {
    const rest = minutes % 60;
    return rest ? `${hours}h ${rest}m` : `${hours}h`;
  }
  const days = Math.floor(hours / 24);
  const restHours = hours % 24;
  return restHours ? `${days}d ${restHours}h` : `${days}d`;
}

export function durationBetween(startIso: string, endIso: string | null, now = Date.now()): string {
  const start = Date.parse(startIso);
  if (Number.isNaN(start)) return "—";
  const end = endIso === null ? now : Date.parse(endIso);
  if (Number.isNaN(end)) return "—";
  return formatDuration((end - start) / 1000);
}

/** Coarse relative time. Stable in tests because it is clamped, not localised. */
export function relativeTime(iso: string | null, now = Date.now()): string {
  if (!iso) return "never";
  const then = Date.parse(iso);
  if (Number.isNaN(then)) return "unknown";
  const seconds = Math.max(0, Math.round((now - then) / 1000));
  if (seconds < 10) return "just now";
  if (seconds < 60) return `${seconds}s ago`;
  const minutes = Math.floor(seconds / 60);
  if (minutes < 60) return `${minutes}m ago`;
  const hours = Math.floor(minutes / 60);
  if (hours < 24) return `${hours}h ago`;
  const days = Math.floor(hours / 24);
  if (days < 30) return `${days}d ago`;
  const months = Math.floor(days / 30);
  if (months < 12) return `${months}mo ago`;
  return `${Math.floor(months / 12)}y ago`;
}

/** "Nov 30, 14:05 UTC" — no Intl, so it renders identically everywhere. */
const MONTHS = [
  "Jan",
  "Feb",
  "Mar",
  "Apr",
  "May",
  "Jun",
  "Jul",
  "Aug",
  "Sep",
  "Oct",
  "Nov",
  "Dec",
] as const;

export function formatTimestamp(iso: string): string {
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return "—";
  const month = MONTHS[date.getUTCMonth()] ?? "???";
  const day = date.getUTCDate();
  const hours = String(date.getUTCHours()).padStart(2, "0");
  const minutes = String(date.getUTCMinutes()).padStart(2, "0");
  return `${month} ${day}, ${hours}:${minutes} UTC`;
}

export function formatPercent(value: number | null, digits = 2): string {
  if (value === null) return "—";
  return `${value.toFixed(digits)}%`;
}

/** A short label for a bare "YYYY-MM-DD" day, e.g. "Nov 30". */
export function formatDay(day: string): string {
  const [year, month, date] = day.split("-");
  const monthIndex = Number(month) - 1;
  const label = MONTHS[monthIndex] ?? "???";
  if (!year || !date) return day;
  return `${label} ${Number(date)}`;
}