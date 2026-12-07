/**
 * The war room: the authenticated, interactive side of the same data.
 *
 * It connects over WebSocket rather than SSE because the war room is where
 * bidirectional behaviour lives (presence, pings, interactive updates) and it is
 * authenticated, so a stateful protocol is acceptable here but not on the public
 * page. Both transports carry the same backplane frames, so behaviour is
 * identical when an incident changes.
 *
 * There is no resume protocol on this socket (ADR 0009), so a reconnect refetches
 * instead of pretending the missed frames will arrive.
 */

import { useCallback, useEffect, useMemo, useRef, useState } from "react";

import { getApiKey, hasApiKey } from "../api/client";
import { incidentsApi, monitorsApi, SEVERITIES } from "../api/endpoints";
import type { Incident, IncidentSeverity, IncidentStatus, MonitorWithState } from "../api/types";
import {
  Badge,
  Banner,
  Button,
  Card,
  DeployList,
  EmptyState,
  Field,
  IncidentTimeline,
  LiveIndicator,
  Spinner,
  TimeAgo,
} from "../components";
import { ApiKeyPrompt } from "../components/ApiKeyPrompt";
import {
  formatTimestamp,
  INCIDENT_STATUS_LABEL,
  SEVERITY_LABEL,
  SEVERITY_TONE,
} from "../lib/format";
import { messageOf, useAsync } from "../lib/useAsync";
import { endpoints } from "../api/endpoints";
import { useWarRoom } from "../realtime/useWarRoom";

const STATUSES: IncidentStatus[] = ["investigating", "identified", "monitoring", "resolved"];

export function WarRoomPage() {
  const [keyVersion, setKeyVersion] = useState(0);
  const connected = hasApiKey();

  const incidents = useAsync(
    () => (connected ? incidentsApi.list({ limit: 100 }) : Promise.resolve<Incident[]>([])),
    [connected, keyVersion],
  );
  const monitors = useAsync(
    () => (connected ? monitorsApi.list() : Promise.resolve<MonitorWithState[]>([])),
    [connected, keyVersion],
  );

  const [selectedId, setSelectedId] = useState<string | null>(null);

  const list = incidents.data ?? [];
  const activeIds = useMemo(
    () => list.filter((incident) => incident.resolved_at === null).map((incident) => incident.id),
    [list],
  );

  // Default to the most urgent thing on screen: an active incident if there is one.
  useEffect(() => {
    if (selectedId !== null) return;
    const first = activeIds[0] ?? list[0]?.id ?? null;
    if (first) setSelectedId(first);
  }, [selectedId, activeIds, list]);

  const detail = useAsync(
    () =>
      connected && selectedId !== null
        ? incidentsApi.get(selectedId)
        : Promise.resolve(null),
    [connected, selectedId, keyVersion],
  );

  const incidentsReload = incidents.reload;
  const detailReload = detail.reload;
  const refreshTimer = useRef<number | undefined>(undefined);

  // Debounced single refetch for a burst of frames.
  const scheduleRefresh = useCallback(() => {
    if (refreshTimer.current !== undefined) window.clearTimeout(refreshTimer.current);
    refreshTimer.current = window.setTimeout(() => {
      incidentsReload();
      detailReload();
    }, 350);
  }, [incidentsReload, detailReload]);

  useEffect(
    () => () => {
      if (refreshTimer.current !== undefined) window.clearTimeout(refreshTimer.current);
    },
    [],
  );

  const socketUrl = useMemo(
    () => endpoints.warRoom(getApiKey() ?? ""),
    // Recomputing when the key changes is the point: a new key means a new socket.
    [keyVersion, connected],
  );

  const room = useWarRoom(scheduleRefresh, { enabled: connected, url: socketUrl });

  if (!connected) {
    return (
      <div className="stack">
        <Card title="War room">
          <div className="stack">
            <p className="field__hint">
              The war room is authenticated: it shows internal notes, lets you post
              updates, and can acknowledge or resolve incidents.
            </p>
            <ApiKeyPrompt onSave={() => setKeyVersion((value) => value + 1)} />
          </div>
        </Card>
      </div>
    );
  }

  return (
    <div className="stack">
      <div className="row row--between">
        <h1>War room</h1>
        <div className="row">
          <LiveIndicator
            state={room.state}
            label={`${room.state} · ${room.received} event${room.received === 1 ? "" : "s"}`}
          />
          <ApiKeyPrompt onSave={() => setKeyVersion((value) => value + 1)} />
        </div>
      </div>

      {incidents.error !== null ? (
        <Banner tone="error" onRetry={incidents.reload}>
          {incidents.error}
        </Banner>
      ) : null}

      {room.state === "unauthorized" ? (
        <Banner tone="error" onRetry={() => setKeyVersion((value) => value + 1)}>
          The API key was rejected. It may have been revoked, or it may be missing the
          <code> read </code> scope.
        </Banner>
      ) : null}

      {room.resyncs > 0 ? (
        <Banner tone="info">
          The live feed fell behind and was reset; the list below was refetched. Nothing
          is lost, because the API is the record.
        </Banner>
      ) : null}

      <div className="war-room">
        <Card
          title={`Incidents${activeIds.length > 0 ? ` (${activeIds.length} active)` : ""}`}
          flush
        >
          {incidents.loading && list.length === 0 ? (
            <div className="row" style={{ justifyContent: "center", padding: 24 }}>
              <Spinner label="Loading incidents" />
            </div>
          ) : list.length === 0 ? (
            <EmptyState
              title="No incidents."
              hint="Declare one below, or wait for a monitor to fail."
            />
          ) : (
            <ul className="pick-list">
              {list.map((incident) => (
                <li key={incident.id}>
                  <button
                    type="button"
                    className="pick-list__item"
                    aria-selected={incident.id === selectedId}
                    onClick={() => setSelectedId(incident.id)}
                  >
                    <span className="pick-list__title">{incident.title}</span>
                    <span className="pick-list__meta">
                      <Badge tone={SEVERITY_TONE[incident.severity]}>
                        {SEVERITY_LABEL[incident.severity]}
                      </Badge>
                      <span>{INCIDENT_STATUS_LABEL[incident.status]}</span>
                      {incident.resolved_at === null ? (
                        <span>open <TimeAgo iso={incident.opened_at} /></span>
                      ) : (
                        <span>resolved <TimeAgo iso={incident.resolved_at} /></span>
                      )}
                    </span>
                  </button>
                </li>
              ))}
            </ul>
          )}
        </Card>

        <div className="stack">
          {detail.data ? (
            <IncidentDetail
              incident={detail.data}
              onChanged={() => {
                detail.reload();
                incidents.reload();
              }}
            />
          ) : detail.loading ? (
            <Card>
              <div className="row" style={{ justifyContent: "center", padding: 24 }}>
                <Spinner label="Loading incident" />
              </div>
            </Card>
          ) : (
            <Card>
              <EmptyState title="Select an incident" hint="Its timeline and actions appear here." />
            </Card>
          )}

          <DeclareIncident
            monitors={monitors.data ?? []}
            onCreated={(id) => {
              setSelectedId(id);
              incidents.reload();
            }}
          />
        </div>
      </div>
    </div>
  );
}

function IncidentDetail({
  incident,
  onChanged,
}: {
  incident: import("../api/types").IncidentWithUpdates;
  onChanged: () => void;
}) {
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  const run = async (label: string, action: () => Promise<unknown>) => {
    setBusy(label);
    setError(null);
    try {
      await action();
      onChanged();
    } catch (failure) {
      setError(messageOf(failure));
    } finally {
      setBusy(null);
    }
  };

  const open = incident.resolved_at === null;

  return (
    <Card
      title={incident.title}
      actions={
        <>
          {incident.acknowledged_at === null && open ? (
            <Button
              size="sm"
              loading={busy === "ack"}
              onClick={() => run("ack", () => incidentsApi.acknowledge(incident.id))}
            >
              Acknowledge
            </Button>
          ) : null}
          {open ? (
            <Button
              size="sm"
              variant="danger"
              loading={busy === "resolve"}
              onClick={() => run("resolve", () => incidentsApi.resolve(incident.id))}
            >
              Resolve
            </Button>
          ) : null}
        </>
      }
    >
      <div className="stack">
        <div className="row">
          <Badge tone={SEVERITY_TONE[incident.severity]}>
            {SEVERITY_LABEL[incident.severity]}
          </Badge>
          <Badge tone={open ? "accent" : "neutral"}>
            {INCIDENT_STATUS_LABEL[incident.status]}
          </Badge>
          {incident.is_public ? <Badge tone="neutral">public</Badge> : <Badge tone="neutral">internal</Badge>}
          {incident.acknowledged_at ? (
            <span className="field__hint">
              acknowledged <TimeAgo iso={incident.acknowledged_at} />
            </span>
          ) : null}
        </div>

        <dl className="kv">
          <dt>Opened</dt>
          <dd>{formatTimestamp(incident.opened_at)}</dd>
          {incident.resolved_at ? (
            <>
              <dt>Resolved</dt>
              <dd>{formatTimestamp(incident.resolved_at)}</dd>
            </>
          ) : null}
          <dt>Source</dt>
          <dd className="mono">{incident.created_by}</dd>
          {incident.monitor_id ? (
            <>
              <dt>Monitor</dt>
              <dd className="mono">{incident.monitor_id}</dd>
            </>
          ) : null}
        </dl>

        {incident.impact ? <p className="incident__impact">{incident.impact}</p> : null}

        {error !== null ? <Banner tone="error">{error}</Banner> : null}

        <IncidentTimeline updates={incident.updates} />

        <DeployList deploys={incident.deploys} />

        {open ? (
          <PostUpdate
            incident={incident}
            busy={busy === "update"}
            onPost={async (status, body, isPublic) => {
              await run("update", () =>
                incidentsApi.update(incident.id, { status, body, is_public: isPublic }),
              );
            }}
          />
        ) : null}
      </div>
    </Card>
  );
}

function PostUpdate({
  incident,
  busy,
  onPost,
}: {
  incident: import("../api/types").IncidentWithUpdates;
  busy: boolean;
  onPost: (status: IncidentStatus, body: string, isPublic: boolean) => Promise<void>;
}) {
  const [status, setStatus] = useState<IncidentStatus>(
    incident.status === "resolved" ? "monitoring" : incident.status,
  );
  const [body, setBody] = useState("");
  const [isPublic, setIsPublic] = useState(true);

  return (
    <form
      className="stack"
      onSubmit={(event) => {
        event.preventDefault();
        if (body.trim() === "") return;
        void onPost(status, body.trim(), isPublic).then(() => setBody(""));
      }}
    >
      <Field label="Post an update" htmlFor="update-status">
        <select
          id="update-status"
          className="select"
          value={status}
          onChange={(event) => setStatus(event.target.value as IncidentStatus)}
        >
          {STATUSES.map((value) => (
            <option key={value} value={value}>
              {INCIDENT_STATUS_LABEL[value]}
            </option>
          ))}
        </select>
      </Field>
      <Field
        label="What changed?"
        htmlFor="update-body"
        hint="Write it for the status page: this text is public unless you untick the box."
      >
        <textarea
          id="update-body"
          className="textarea"
          value={body}
          onChange={(event) => setBody(event.target.value)}
          placeholder="We have identified the cause and are rolling back…"
        />
      </Field>
      <div className="row row--between">
        <label className="checkbox">
          <input
            type="checkbox"
            checked={isPublic}
            onChange={(event) => setIsPublic(event.target.checked)}
          />
          Visible on the public status page
        </label>
        <Button type="submit" variant="primary" loading={busy} disabled={body.trim() === ""}>
          Post update
        </Button>
      </div>
    </form>
  );
}

function DeclareIncident({
  monitors,
  onCreated,
}: {
  monitors: readonly MonitorWithState[];
  onCreated: (id: string) => void;
}) {
  const [title, setTitle] = useState("");
  const [severity, setSeverity] = useState<IncidentSeverity>("major");
  const [impact, setImpact] = useState("");
  const [monitorId, setMonitorId] = useState("");
  const [isPublic, setIsPublic] = useState(true);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  return (
    <Card title="Declare an incident">
      <form
        className="stack"
        onSubmit={(event) => {
          event.preventDefault();
          setBusy(true);
          setError(null);
          incidentsApi
            .create({
              title: title.trim(),
              severity,
              impact: impact.trim() === "" ? null : impact.trim(),
              monitor_id: monitorId === "" ? null : monitorId,
              is_public: isPublic,
            })
            .then((created) => {
              setTitle("");
              setImpact("");
              onCreated(created.id);
            })
            .catch((failure: unknown) => setError(messageOf(failure)))
            .finally(() => setBusy(false));
        }}
      >
        <Field label="Title" htmlFor="declare-title">
          <input
            id="declare-title"
            className="input"
            value={title}
            onChange={(event) => setTitle(event.target.value)}
            placeholder="Checkout API is timing out"
          />
        </Field>

        <div className="form-grid">
          <Field label="Severity" htmlFor="declare-severity">
            <select
              id="declare-severity"
              className="select"
              value={severity}
              onChange={(event) => setSeverity(event.target.value as IncidentSeverity)}
            >
              {SEVERITIES.map((value) => (
                <option key={value} value={value}>
                  {SEVERITY_LABEL[value]}
                </option>
              ))}
            </select>
          </Field>
          <Field
            label="Monitor"
            htmlFor="declare-monitor"
            hint="Optional: attach it to a component."
          >
            <select
              id="declare-monitor"
              className="select"
              value={monitorId}
              onChange={(event) => setMonitorId(event.target.value)}
            >
              <option value="">No monitor</option>
              {monitors.map((monitor) => (
                <option key={monitor.id} value={monitor.id}>
                  {monitor.name}
                </option>
              ))}
            </select>
          </Field>
        </div>

        <Field label="Impact" htmlFor="declare-impact">
          <textarea
            id="declare-impact"
            className="textarea"
            value={impact}
            onChange={(event) => setImpact(event.target.value)}
            placeholder="Customers may see elevated error rates."
          />
        </Field>

        {error !== null ? <Banner tone="error">{error}</Banner> : null}

        <div className="row row--between">
          <label className="checkbox">
            <input
              type="checkbox"
              checked={isPublic}
              onChange={(event) => setIsPublic(event.target.checked)}
            />
            Show on the public status page
          </label>
          <Button type="submit" variant="primary" loading={busy} disabled={title.trim() === ""}>
            Declare incident
          </Button>
        </div>
      </form>
    </Card>
  );
}