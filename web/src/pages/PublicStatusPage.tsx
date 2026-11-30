/**
 * The public status page.
 *
 * Everything here is unauthenticated, so the page trusts only what the public
 * endpoints return: no monitor configuration, no keys, no per-vantage detail.
 *
 * Live behaviour: the SSE stream carries incident events. When one arrives the page
 * refetches the aggregate rather than patching state from the event payload —
 * a status page's job is to show the current truth, and re-querying the source of
 * truth is how it stays true after several events race each other. Refreshes are
 * debounced so a burst of updates costs one request, not one per event.
 */

import { useCallback, useEffect, useRef, useState } from "react";

import { publicApi } from "../api/endpoints";
import type { PublicIncident, PublicIncidentDetail, PublicUptime } from "../api/types";
import {
  Badge,
  Banner,
  Card,
  EmptyState,
  IncidentTimeline,
  LiveIndicator,
  Spinner,
  StatusBadge,
  TimeAgo,
  UptimeBars,
  UptimeBarsPlaceholder,
} from "../components";
import {
  formatDuration,
  formatPercent,
  formatTimestamp,
  SEVERITY_LABEL,
  SEVERITY_TONE,
  STATUS_TONE,
} from "../lib/format";
import { messageOf, useAsync } from "../lib/useAsync";
import { usePublicStream } from "../realtime/usePublicStream";

const HERO_TITLE: Record<string, string> = {
  up: "All systems operational",
  degraded: "Degraded performance",
  down: "Active outage",
  unknown: "Status unknown",
};

export function PublicStatusPage() {
  const status = useAsync(() => publicApi.status(), []);
  const history = useAsync(() => publicApi.incidents(90, 30), []);

  const [uptimes, setUptimes] = useState<Record<string, PublicUptime>>({});
  const [uptimeError, setUptimeError] = useState<string | null>(null);

  const ids = (status.data?.monitors ?? []).map((monitor) => monitor.id);
  const idKey = ids.join(",");

  // Per-day history is a second request per monitor. Sequential would be a
  // waterfall; parallel is one round trip and N responses.
  useEffect(() => {
    if (idKey === "") return;
    let cancelled = false;
    setUptimeError(null);

    Promise.all(
      idKey.split(",").map(async (id) => {
        const uptime = await publicApi.uptime(id, 90);
        return [id, uptime] as const;
      }),
    )
      .then((entries) => {
        if (cancelled) return;
        setUptimes(Object.fromEntries(entries));
      })
      .catch((error: unknown) => {
        if (cancelled) return;
        // Bars are a nice-to-have: the status itself must still render.
        setUptimeError(messageOf(error));
      });

    return () => {
      cancelled = true;
    };
  }, [idKey]);

  const statusReload = status.reload;
  const historyReload = history.reload;
  const refreshTimer = useRef<number | undefined>(undefined);

  const scheduleRefresh = useCallback(() => {
    if (refreshTimer.current !== undefined) window.clearTimeout(refreshTimer.current);
    refreshTimer.current = window.setTimeout(() => {
      statusReload();
      historyReload();
    }, 400);
  }, [statusReload, historyReload]);

  useEffect(
    () => () => {
      if (refreshTimer.current !== undefined) window.clearTimeout(refreshTimer.current);
    },
    [],
  );

  const stream = usePublicStream(scheduleRefresh);

  // A resync means replay may have a gap, so refetch immediately rather than wait
  // for the next event to arrive.
  const resyncs = stream.resyncs;
  useEffect(() => {
    if (resyncs > 0) {
      statusReload();
      historyReload();
    }
  }, [resyncs, statusReload, historyReload]);

  if (status.loading && status.data === null) {
    // Full-height placeholder: a short first paint lets the footer move as content
    // arrives, which is a layout shift the visitor actually sees.
    return (
      <div className="loading-screen">
        <Card>
          <div className="row" style={{ justifyContent: "center", padding: 24 }}>
            <Spinner label="Loading status" />
            <span className="field__hint">Loading status…</span>
          </div>
        </Card>
      </div>
    );
  }

  if (status.error !== null && status.data === null) {
    return (
      <Banner tone="error" onRetry={status.reload}>
        Could not load the status page: {status.error}
      </Banner>
    );
  }

  const data = status.data;
  if (data === null) {
    return <Banner tone="error" onRetry={status.reload}>No status data.</Banner>;
  }

  const overall = data.overall_status;
  const active = data.active_incidents;
  const details = history.data ?? [];
  const byId = new Map(details.map((incident) => [incident.id, incident]));
  const resolved = details.filter((incident) => incident.resolved_at !== null).slice(0, 10);

  return (
    <div className="stack">
      <section className={`hero hero--${STATUS_TONE[overall]}`} aria-live="polite">
        <span className="hero__pulse" aria-hidden="true" />
        <div className="spread">
          <h1 className="hero__title">{HERO_TITLE[overall] ?? "Status unknown"}</h1>
          <p className="hero__subtitle">
            {data.monitors.length === 0
              ? "No public components are configured yet."
              : `${data.monitors.length} component${data.monitors.length === 1 ? "" : "s"} monitored · updated `}
            {data.monitors.length === 0 ? null : <TimeAgo iso={data.generated_at} />}
          </p>
        </div>
        <LiveIndicator
          state={stream.state}
          label={stream.state === "live" ? "live" : stream.state}
        />
      </section>

      {status.error !== null ? (
        <Banner tone="error" onRetry={status.reload}>
          Showing the last known status. Refresh failed: {status.error}
        </Banner>
      ) : null}

      {active.length > 0 ? (
        <Card title={`Active incident${active.length === 1 ? "" : "s"}`} flush>
          <div className="stack" style={{ padding: 16 }}>
            {active.map((incident) => (
              <IncidentCard
                key={incident.id}
                incident={incident}
                detail={byId.get(incident.id)}
                active
              />
            ))}
          </div>
        </Card>
      ) : null}

      <Card title="Components" flush>
        {data.monitors.length === 0 ? (
          <EmptyState
            title="No public components yet."
            hint="Mark a monitor as public to show it here."
          />
        ) : (
          <div className="components">
            {data.monitors.map((monitor) => {
              const uptime = uptimes[monitor.id];
              return (
                <div className="component" key={monitor.id}>
                  <div>
                    <div className="component__name">{monitor.name}</div>
                    <div className="component__meta">
                      <span className="mono">{hostOf(monitor.url)}</span>
                      {monitor.last_check_at ? (
                        <span>
                          checked <TimeAgo iso={monitor.last_check_at} />
                        </span>
                      ) : (
                        <span>awaiting first check</span>
                      )}
                    </div>
                  </div>
                  <div className="component__right">
                    <span className="component__uptime" title="90-day uptime">
                      {formatPercent(monitor.uptime_90d_pct)}
                    </span>
                    <StatusBadge status={monitor.status} />
                  </div>
                  {uptime ? (
                    <UptimeBars series={uptime.series} label="90-day daily uptime" />
                  ) : (
                    <UptimeBarsPlaceholder />
                  )}
                </div>
              );
            })}
          </div>
        )}
      </Card>

      {uptimeError !== null ? (
        <Banner tone="info">
          Uptime history is unavailable right now ({uptimeError}). Current status is
          unaffected.
        </Banner>
      ) : null}

      {resolved.length > 0 ? (
        <Card title="Past incidents" flush>
          <div className="stack" style={{ padding: 16 }}>
            {resolved.map((incident) => (
              <IncidentCard
                key={incident.id}
                incident={incident}
                detail={incident}
                active={false}
              />
            ))}
          </div>
        </Card>
      ) : null}

      <SubscribeCard monitors={data.monitors.length} />
    </div>
  );
}

function IncidentCard({
  incident,
  detail,
  active,
}: {
  incident: PublicIncident;
  detail: PublicIncidentDetail | undefined;
  active: boolean;
}) {
  const tone = SEVERITY_TONE[incident.severity] ?? "neutral";

  return (
    <article
      className={`incident incident--${tone}`}
      aria-label={`${SEVERITY_LABEL[incident.severity] ?? incident.severity} incident: ${incident.title}`}
    >
      <div className="row row--between">
        <h3 className="incident__title">{incident.title}</h3>
        <div className="row" style={{ gap: 6 }}>
          <Badge tone={tone}>{SEVERITY_LABEL[incident.severity] ?? incident.severity}</Badge>
          <Badge tone={active ? "accent" : "neutral"}>
            {active ? "Ongoing" : "Resolved"}
          </Badge>
        </div>
      </div>

      <div className="incident__meta">
        <span>Opened {formatTimestamp(incident.opened_at)}</span>
        <span>
          {active
            ? `Duration ${formatDuration((Date.now() - Date.parse(incident.opened_at)) / 1000)}`
            : incident.resolved_at
              ? `Duration ${formatDuration(
                  (Date.parse(incident.resolved_at) - Date.parse(incident.opened_at)) / 1000,
                )}`
              : ""}
        </span>
        {incident.monitor_name ? <span>{incident.monitor_name}</span> : null}
      </div>

      {incident.impact ? <p className="incident__impact">{incident.impact}</p> : null}

      {detail && detail.updates.length > 0 ? (
        <details>
          <summary className="field__hint" style={{ cursor: "pointer" }}>
            {detail.updates.length} update{detail.updates.length === 1 ? "" : "s"}
          </summary>
          <div style={{ marginTop: 12 }}>
            <IncidentTimeline updates={detail.updates} />
          </div>
        </details>
      ) : null}
    </article>
  );
}

function SubscribeCard({ monitors }: { monitors: number }) {
  return (
    <Card title="Stay informed">
      <div className="stack stack--tight">
        <p className="field__hint">
          This page updates itself while it is open, and can be read by anything on the
          network: a browser tab, a terminal, or your own dashboard.
        </p>
        <dl className="kv">
          <dt>Live stream</dt>
          <dd>
            <code>GET /api/v1/public/stream</code> — Server-Sent Events, resumes
            automatically from the last event received.
          </dd>
          <dt>Status JSON</dt>
          <dd>
            <a href="/api/v1/public/status">
              <code>/api/v1/public/status</code>
            </a>{" "}
            — poll it from a script; no key required.
          </dd>
          <dt>Incident history</dt>
          <dd>
            <a href="/api/v1/public/incidents">
              <code>/api/v1/public/incidents</code>
            </a>{" "}
            — the last 90 days, with public updates only.
          </dd>
        </dl>
        <p className="field__hint">
          {monitors === 0
            ? "Nothing is published yet."
            : "Component-level uptime history is available per monitor at /api/v1/public/monitors/{id}/uptime."}
        </p>
      </div>
    </Card>
  );
}

/** The hostname is what a visitor reads; the path is noise. */
function hostOf(url: string): string {
  try {
    return new URL(url).host;
  } catch {
    return url;
  }
}