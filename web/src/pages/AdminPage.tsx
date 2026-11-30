/**
 * The admin console: monitor configuration, alerting, and the delivery ledger.
 *
 * Three separate surfaces, so they are three tabs rather than one long page. Each
 * tab owns its own data load: the monitors endpoint is the most expensive and the
 * deliveries ledger is the least useful on first paint, so neither should slow the
 * other down.
 *
 * Destructive actions are two-step inline confirmations, not `window.confirm` — a
 * native dialog blocks the event loop and cannot be styled, and "click again to
 * confirm" is equally deliberate.
 */

import { useState } from "react";

import { hasApiKey } from "../api/client";
import { alertsApi, monitorsApi } from "../api/endpoints";
import type {
  AlertChannel,
  AlertChannelCreateInput,
  ChannelKind,
  MonitorWithState,
} from "../api/types";
import {
  Badge,
  Banner,
  Button,
  Card,
  EmptyState,
  Field,
  Spinner,
  StatusBadge,
  TimeAgo,
} from "../components";
import { ApiKeyPrompt } from "../components/ApiKeyPrompt";
import { formatTimestamp } from "../lib/format";
import { messageOf, useAsync } from "../lib/useAsync";

type Tab = "monitors" | "alerting" | "deliveries" | "connect";

const TABS: { id: Tab; label: string }[] = [
  { id: "monitors", label: "Monitors" },
  { id: "alerting", label: "Alerting" },
  { id: "deliveries", label: "Deliveries" },
  { id: "connect", label: "Connect" },
];

export function AdminPage() {
  const [keyVersion, setKeyVersion] = useState(0);
  const [tab, setTab] = useState<Tab>("monitors");
  const connected = hasApiKey();

  if (!connected) {
    return (
      <div className="stack">
        <Card title="Admin">
          <div className="stack">
            <p className="field__hint">
              Configuration requires an API key with the <code>admin</code> scope.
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
        <h1>Admin</h1>
        <ApiKeyPrompt onSave={() => setKeyVersion((value) => value + 1)} />
      </div>

      <div className="tabs" role="tablist" aria-label="Admin sections">
        {TABS.map((item) => (
          <button
            key={item.id}
            type="button"
            role="tab"
            className="tab"
            aria-selected={tab === item.id}
            onClick={() => setTab(item.id)}
          >
            {item.label}
          </button>
        ))}
      </div>

      {tab === "monitors" ? <MonitorsTab key={keyVersion} /> : null}
      {tab === "alerting" ? <AlertingTab key={keyVersion} /> : null}
      {tab === "deliveries" ? <DeliveriesTab key={keyVersion} /> : null}
      {tab === "connect" ? <ConnectTab onKeySaved={() => setKeyVersion((v) => v + 1)} /> : null}
    </div>
  );
}

// ── monitors ────────────────────────────────────────────────────────────────

interface FormValues {
  name: string;
  url: string;
  method: string;
  expected_status: string;
  interval_seconds: string;
  timeout_ms: string;
  consecutive_failures_to_open: string;
  consecutive_successes_to_close: string;
  min_dwell_seconds: string;
  quorum_required: string;
  is_public: boolean;
  is_active: boolean;
}

const BLANK: FormValues = {
  name: "",
  url: "",
  method: "GET",
  expected_status: "200",
  interval_seconds: "60",
  timeout_ms: "5000",
  consecutive_failures_to_open: "3",
  consecutive_successes_to_close: "2",
  min_dwell_seconds: "60",
  quorum_required: "1",
  is_public: true,
  is_active: true,
};

function toForm(monitor: MonitorWithState): FormValues {
  return {
    name: monitor.name,
    url: monitor.url,
    method: monitor.method,
    expected_status: String(monitor.expected_status),
    interval_seconds: String(monitor.interval_seconds),
    timeout_ms: String(monitor.timeout_ms),
    consecutive_failures_to_open: String(monitor.consecutive_failures_to_open),
    consecutive_successes_to_close: String(monitor.consecutive_successes_to_close),
    min_dwell_seconds: String(monitor.min_dwell_seconds),
    quorum_required: String(monitor.quorum_required),
    is_public: monitor.is_public,
    is_active: monitor.is_active,
  };
}

function numberOf(value: string): number | undefined {
  if (value.trim() === "") return undefined;
  const parsed = Number(value);
  return Number.isFinite(parsed) ? parsed : undefined;
}

function MonitorsTab() {
  const monitors = useAsync(() => monitorsApi.list(), []);
  const [editing, setEditing] = useState<MonitorWithState | null>(null);
  const [values, setValues] = useState<FormValues>(BLANK);
  const [formOpen, setFormOpen] = useState(false);
  const [confirming, setConfirming] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  const set = <K extends keyof FormValues>(key: K, value: FormValues[K]) =>
    setValues((current) => ({ ...current, [key]: value }));

  const startCreate = () => {
    setEditing(null);
    setValues(BLANK);
    setNotice(null);
    setError(null);
    setFormOpen(true);
  };

  const startEdit = (monitor: MonitorWithState) => {
    setEditing(monitor);
    setValues(toForm(monitor));
    setNotice(null);
    setError(null);
    setFormOpen(true);
  };

  const submit = async () => {
    setBusy(true);
    setError(null);
    setNotice(null);
    const input = {
      name: values.name.trim(),
      url: values.url.trim(),
      method: values.method,
      expected_status: numberOf(values.expected_status),
      interval_seconds: numberOf(values.interval_seconds),
      timeout_ms: numberOf(values.timeout_ms),
      consecutive_failures_to_open: numberOf(values.consecutive_failures_to_open),
      consecutive_successes_to_close: numberOf(values.consecutive_successes_to_close),
      min_dwell_seconds: numberOf(values.min_dwell_seconds),
      quorum_required: numberOf(values.quorum_required),
      is_public: values.is_public,
      is_active: values.is_active,
    };
    try {
      if (editing) {
        await monitorsApi.update(editing.id, input);
        setNotice(`Saved “${input.name}”.`);
      } else {
        await monitorsApi.create(input);
        setNotice(`Created “${input.name}”.`);
      }
      setFormOpen(false);
      setEditing(null);
      setValues(BLANK);
      monitors.reload();
    } catch (failure) {
      setError(messageOf(failure));
    } finally {
      setBusy(false);
    }
  };

  const remove = async (monitor: MonitorWithState) => {
    setBusy(true);
    setError(null);
    try {
      await monitorsApi.remove(monitor.id);
      setNotice(`Deleted “${monitor.name}”.`);
      setConfirming(null);
      monitors.reload();
    } catch (failure) {
      setError(messageOf(failure));
    } finally {
      setBusy(false);
    }
  };

  const rows = monitors.data ?? [];

  return (
    <div className="stack">
      {monitors.error !== null ? (
        <Banner tone="error" onRetry={monitors.reload}>
          {monitors.error}
        </Banner>
      ) : null}
      {error !== null ? <Banner tone="error">{error}</Banner> : null}
      {notice !== null ? <Banner tone="ok">{notice}</Banner> : null}

      <Card
        title="Monitors"
        flush
        actions={
          <Button size="sm" variant="primary" onClick={startCreate}>
            Create monitor
          </Button>
        }
      >
        {monitors.loading && rows.length === 0 ? (
          <div className="row" style={{ justifyContent: "center", padding: 24 }}>
            <Spinner label="Loading monitors" />
          </div>
        ) : rows.length === 0 ? (
          <EmptyState title="No monitors yet." hint="Create one to start probing." />
        ) : (
          <div className="table--scroll">
            <table className="table">
              <thead>
                <tr>
                  <th>Name</th>
                  <th>Status</th>
                  <th>Visibility</th>
                  <th>Interval</th>
                  <th>Last check</th>
                  <th>Next run</th>
                  <th />
                </tr>
              </thead>
              <tbody>
                {rows.map((monitor) => (
                  <tr key={monitor.id}>
                    <td>
                      <div style={{ fontWeight: 560 }}>{monitor.name}</div>
                      <div className="field__hint mono">{hostOf(monitor.url)}</div>
                    </td>
                    <td>
                      <StatusBadge status={monitor.state.current_status} />
                    </td>
                    <td>
                      <div className="row" style={{ gap: 4 }}>
                        <Badge tone={monitor.is_public ? "accent" : "neutral"}>
                          {monitor.is_public ? "public" : "private"}
                        </Badge>
                        <Badge tone={monitor.is_active ? "ok" : "neutral"}>
                          {monitor.is_active ? "active" : "paused"}
                        </Badge>
                      </div>
                    </td>
                    <td className="mono">{monitor.interval_seconds}s</td>
                    <td>
                      <TimeAgo iso={monitor.state.last_check_at} />
                    </td>
                    <td>
                      <TimeAgo iso={monitor.state.next_run_at} />
                    </td>
                    <td>
                      <div className="row" style={{ gap: 4, justifyContent: "flex-end" }}>
                        <Button size="sm" variant="ghost" onClick={() => startEdit(monitor)}>
                          Edit
                        </Button>
                        {confirming === monitor.id ? (
                          <Button
                            size="sm"
                            variant="danger"
                            loading={busy}
                            onClick={() => void remove(monitor)}
                          >
                            Confirm delete
                          </Button>
                        ) : (
                          <Button
                            size="sm"
                            variant="ghost"
                            onClick={() => setConfirming(monitor.id)}
                          >
                            Delete
                          </Button>
                        )}
                      </div>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </Card>

      {formOpen ? (
        <Card title={editing ? `Edit “${editing.name}”` : "Create monitor"}>
          <form
            className="stack"
            onSubmit={(event) => {
              event.preventDefault();
              void submit();
            }}
          >
            <div className="form-grid">
              <Field label="Name" htmlFor="monitor-name">
                <input
                  id="monitor-name"
                  className="input"
                  value={values.name}
                  onChange={(event) => set("name", event.target.value)}
                  required
                />
              </Field>
              <Field label="URL" htmlFor="monitor-url">
                <input
                  id="monitor-url"
                  className="input"
                  value={values.url}
                  onChange={(event) => set("url", event.target.value)}
                  placeholder="https://example.com/healthz"
                  required
                />
              </Field>
              <Field label="Method" htmlFor="monitor-method">
                <select
                  id="monitor-method"
                  className="select"
                  value={values.method}
                  onChange={(event) => set("method", event.target.value)}
                >
                  <option value="GET">GET</option>
                  <option value="HEAD">HEAD</option>
                  <option value="POST">POST</option>
                </select>
              </Field>
              <Field
                label="Expected status"
                htmlFor="monitor-expected"
                hint="Anything else counts as a failure."
              >
                <input
                  id="monitor-expected"
                  className="input"
                  type="number"
                  value={values.expected_status}
                  onChange={(event) => set("expected_status", event.target.value)}
                />
              </Field>
              <Field label="Interval (seconds)" htmlFor="monitor-interval">
                <input
                  id="monitor-interval"
                  className="input"
                  type="number"
                  value={values.interval_seconds}
                  onChange={(event) => set("interval_seconds", event.target.value)}
                />
              </Field>
              <Field label="Timeout (ms)" htmlFor="monitor-timeout">
                <input
                  id="monitor-timeout"
                  className="input"
                  type="number"
                  value={values.timeout_ms}
                  onChange={(event) => set("timeout_ms", event.target.value)}
                />
              </Field>
              <Field
                label="Failures to open"
                htmlFor="monitor-open"
                hint="Hysteresis: one bad sample is not an outage."
              >
                <input
                  id="monitor-open"
                  className="input"
                  type="number"
                  value={values.consecutive_failures_to_open}
                  onChange={(event) => set("consecutive_failures_to_open", event.target.value)}
                />
              </Field>
              <Field label="Successes to close" htmlFor="monitor-close">
                <input
                  id="monitor-close"
                  className="input"
                  type="number"
                  value={values.consecutive_successes_to_close}
                  onChange={(event) => set("consecutive_successes_to_close", event.target.value)}
                />
              </Field>
              <Field
                label="Min dwell (seconds)"
                htmlFor="monitor-dwell"
                hint="Ignore flaps shorter than this."
              >
                <input
                  id="monitor-dwell"
                  className="input"
                  type="number"
                  value={values.min_dwell_seconds}
                  onChange={(event) => set("min_dwell_seconds", event.target.value)}
                />
              </Field>
              <Field
                label="Quorum"
                htmlFor="monitor-quorum"
                hint="How many vantages must agree. 1 = single-vantage."
              >
                <input
                  id="monitor-quorum"
                  className="input"
                  type="number"
                  value={values.quorum_required}
                  onChange={(event) => set("quorum_required", event.target.value)}
                />
              </Field>
            </div>

            <div className="row">
              <label className="checkbox">
                <input
                  type="checkbox"
                  checked={values.is_public}
                  onChange={(event) => set("is_public", event.target.checked)}
                />
                Show on the public status page
              </label>
              <label className="checkbox">
                <input
                  type="checkbox"
                  checked={values.is_active}
                  onChange={(event) => set("is_active", event.target.checked)}
                />
                Actively probe this monitor
              </label>
            </div>

            <div className="row">
              <Button
                type="submit"
                variant="primary"
                loading={busy}
                disabled={values.name.trim() === "" || values.url.trim() === ""}
              >
                {editing ? "Save changes" : "Create monitor"}
              </Button>
              <Button
                type="button"
                variant="ghost"
                onClick={() => {
                  setFormOpen(false);
                  setEditing(null);
                }}
              >
                Cancel
              </Button>
            </div>
          </form>
        </Card>
      ) : null}
    </div>
  );
}

// ── alerting ────────────────────────────────────────────────────────────────

const CONFIG_FIELDS: Record<ChannelKind, { key: string; label: string; required: boolean }[]> = {
  slack: [{ key: "webhook_url", label: "Slack webhook URL", required: true }],
  discord: [{ key: "webhook_url", label: "Discord webhook URL", required: true }],
  webhook: [
    { key: "url", label: "Endpoint URL", required: true },
    { key: "secret", label: "Signing secret (optional)", required: false },
  ],
  email: [
    { key: "endpoint", label: "Provider API endpoint", required: true },
    { key: "to", label: "Recipient", required: true },
    { key: "api_key", label: "Provider API key", required: false },
    { key: "from", label: "From address", required: false },
  ],
};

function AlertingTab() {
  const channels = useAsync(() => alertsApi.channels(), []);
  const policies = useAsync(() => alertsApi.policies(), []);
  const monitors = useAsync(() => monitorsApi.list(), []);

  const [name, setName] = useState("");
  const [kind, setKind] = useState<ChannelKind>("slack");
  const [config, setConfig] = useState<Record<string, string>>({});
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [confirming, setConfirming] = useState<string | null>(null);

  const channelRows = channels.data ?? [];
  const channelName = (id: string) => channelRows.find((row) => row.id === id)?.name ?? id;

  const createChannel = async () => {
    setBusy(true);
    setError(null);
    setNotice(null);
    const payload: AlertChannelCreateInput = {
      name: name.trim(),
      kind,
      config: Object.fromEntries(Object.entries(config).filter(([, value]) => value.trim() !== "")),
    };
    try {
      await alertsApi.createChannel(payload);
      setNotice(`Created channel “${payload.name}”.`);
      setName("");
      setConfig({});
      channels.reload();
    } catch (failure) {
      setError(messageOf(failure));
    } finally {
      setBusy(false);
    }
  };

  const removeChannel = async (channel: AlertChannel) => {
    setBusy(true);
    setError(null);
    try {
      await alertsApi.deleteChannel(channel.id);
      setNotice(`Deleted channel “${channel.name}”.`);
      setConfirming(null);
      channels.reload();
    } catch (failure) {
      setError(messageOf(failure));
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="stack">
      {channels.error !== null ? (
        <Banner tone="error" onRetry={channels.reload}>
          {channels.error}
        </Banner>
      ) : null}
      {error !== null ? <Banner tone="error">{error}</Banner> : null}
      {notice !== null ? <Banner tone="ok">{notice}</Banner> : null}

      <Card title="Channels" flush>
        {channelRows.length === 0 ? (
          <EmptyState title="No channels." hint="Add one below to start paging people." />
        ) : (
          <div className="table--scroll">
            <table className="table">
              <thead>
                <tr>
                  <th>Name</th>
                  <th>Kind</th>
                  <th>Active</th>
                  <th>Created</th>
                  <th />
                </tr>
              </thead>
              <tbody>
                {channelRows.map((channel) => (
                  <tr key={channel.id}>
                    <td>{channel.name}</td>
                    <td className="mono">{channel.kind}</td>
                    <td>
                      <Badge tone={channel.is_active ? "ok" : "neutral"}>
                        {channel.is_active ? "active" : "inactive"}
                      </Badge>
                    </td>
                    <td className="field__hint">{formatTimestamp(channel.created_at)}</td>
                    <td>
                      <div className="row" style={{ justifyContent: "flex-end" }}>
                        {confirming === channel.id ? (
                          <Button
                            size="sm"
                            variant="danger"
                            loading={busy}
                            onClick={() => void removeChannel(channel)}
                          >
                            Confirm delete
                          </Button>
                        ) : (
                          <Button
                            size="sm"
                            variant="ghost"
                            onClick={() => setConfirming(channel.id)}
                          >
                            Delete
                          </Button>
                        )}
                      </div>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </Card>

      <Card title="Add a channel">
        <form
          className="stack"
          onSubmit={(event) => {
            event.preventDefault();
            void createChannel();
          }}
        >
          <div className="form-grid">
            <Field label="Name" htmlFor="channel-name">
              <input
                id="channel-name"
                className="input"
                value={name}
                onChange={(event) => setName(event.target.value)}
                placeholder="#oncall"
                required
              />
            </Field>
            <Field
              label="Kind"
              htmlFor="channel-kind"
              hint="Email goes over an HTTP API, never SMTP."
            >
              <select
                id="channel-kind"
                className="select"
                value={kind}
                onChange={(event) => {
                  setKind(event.target.value as ChannelKind);
                  setConfig({});
                }}
              >
                <option value="slack">Slack</option>
                <option value="discord">Discord</option>
                <option value="webhook">Webhook</option>
                <option value="email">Email</option>
              </select>
            </Field>
            {CONFIG_FIELDS[kind].map((field) => (
              <Field
                key={field.key}
                label={field.label}
                htmlFor={`channel-${field.key}`}
                hint={field.key === "secret" ? "Used to sign the payload with HMAC-SHA256." : undefined}
              >
                <input
                  id={`channel-${field.key}`}
                  className="input"
                  value={config[field.key] ?? ""}
                  onChange={(event) =>
                    setConfig((current) => ({ ...current, [field.key]: event.target.value }))
                  }
                  required={field.required}
                  type={field.key.includes("secret") || field.key.includes("api_key") ? "password" : "text"}
                />
              </Field>
            ))}
          </div>
          <div className="row">
            <Button type="submit" variant="primary" loading={busy} disabled={name.trim() === ""}>
              Add channel
            </Button>
          </div>
        </form>
      </Card>

      <Card title="Escalation policies" flush>
        {policies.loading ? (
          <div className="row" style={{ justifyContent: "center", padding: 24 }}>
            <Spinner label="Loading policies" />
          </div>
        ) : (policies.data ?? []).length === 0 ? (
          <EmptyState
            title="No escalation policies."
            hint="Without one, incidents open and nobody is paged."
          />
        ) : (
          <div className="table--scroll">
            <table className="table">
              <thead>
                <tr>
                  <th>Name</th>
                  <th>Applies to</th>
                  <th>Steps</th>
                </tr>
              </thead>
              <tbody>
                {(policies.data ?? []).map((policy) => (
                  <tr key={policy.id}>
                    <td>{policy.name}</td>
                    <td className="field__hint">
                      {policy.monitor_id === null ? "default (all monitors)" : shortId(policy.monitor_id)}
                    </td>
                    <td>
                      <div className="row" style={{ gap: 4 }}>
                        {policy.steps.map((step) => (
                          <Badge key={step.id} tone="neutral">
                            {step.delay_seconds}s → {channelName(step.channel_id)}
                          </Badge>
                        ))}
                      </div>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </Card>

      <PolicyForm
        channels={channelRows}
        monitors={monitors.data ?? []}
        onCreated={() => {
          policies.reload();
          setNotice("Created escalation policy.");
        }}
      />
    </div>
  );
}

function PolicyForm({
  channels,
  monitors,
  onCreated,
}: {
  channels: readonly AlertChannel[];
  monitors: readonly MonitorWithState[];
  onCreated: () => void;
}) {
  const [name, setName] = useState("");
  const [monitorId, setMonitorId] = useState("");
  const [steps, setSteps] = useState<{ channel_id: string; delay_seconds: string }[]>([
    { channel_id: "", delay_seconds: "0" },
  ]);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  const updateStep = (index: number, patch: Partial<{ channel_id: string; delay_seconds: string }>) =>
    setSteps((current) => current.map((step, position) => (position === index ? { ...step, ...patch } : step)));

  const submit = async () => {
    setBusy(true);
    setError(null);
    setNotice(null);
    try {
      await alertsApi.createPolicy({
        name: name.trim(),
        monitor_id: monitorId === "" ? null : monitorId,
        steps: steps.map((step) => ({
          channel_id: step.channel_id,
          delay_seconds: Number(step.delay_seconds || "0"),
        })),
      });
      setName("");
      setMonitorId("");
      setSteps([{ channel_id: "", delay_seconds: "0" }]);
      setNotice("Created escalation policy.");
      onCreated();
    } catch (failure) {
      setError(messageOf(failure));
    } finally {
      setBusy(false);
    }
  };

  const ready = name.trim() !== "" && steps.every((step) => step.channel_id !== "");

  return (
    <Card title="Add an escalation policy">
      <form
        className="stack"
        onSubmit={(event) => {
          event.preventDefault();
          void submit();
        }}
      >
        <div className="form-grid">
          <Field label="Name" htmlFor="policy-name">
            <input
              id="policy-name"
              className="input"
              value={name}
              onChange={(event) => setName(event.target.value)}
              placeholder="default"
              required
            />
          </Field>
          <Field
            label="Applies to"
            htmlFor="policy-monitor"
            hint="Leave empty for the default policy."
          >
            <select
              id="policy-monitor"
              className="select"
              value={monitorId}
              onChange={(event) => setMonitorId(event.target.value)}
            >
              <option value="">All monitors (default)</option>
              {monitors.map((monitor) => (
                <option key={monitor.id} value={monitor.id}>
                  {monitor.name}
                </option>
              ))}
            </select>
          </Field>
        </div>

        <div className="stack stack--tight">
          <span className="field__label">Steps</span>
          {steps.map((step, index) => (
            <div className="row" key={index}>
              <Field label={`Step ${index + 1} channel`} htmlFor={`step-channel-${index}`}>
                <select
                  id={`step-channel-${index}`}
                  className="select"
                  value={step.channel_id}
                  onChange={(event) => updateStep(index, { channel_id: event.target.value })}
                  required
                >
                  <option value="">Choose a channel…</option>
                  {channels.map((channel) => (
                    <option key={channel.id} value={channel.id}>
                      {channel.name} ({channel.kind})
                    </option>
                  ))}
                </select>
              </Field>
              <Field label="Delay (seconds)" htmlFor={`step-delay-${index}`}>
                <input
                  id={`step-delay-${index}`}
                  className="input"
                  type="number"
                  min={0}
                  value={step.delay_seconds}
                  onChange={(event) => updateStep(index, { delay_seconds: event.target.value })}
                />
              </Field>
              <Button
                type="button"
                variant="ghost"
                size="sm"
                disabled={steps.length === 1}
                onClick={() => setSteps((current) => current.filter((_, position) => position !== index))}
              >
                Remove
              </Button>
            </div>
          ))}
          <div className="row">
            <Button
              type="button"
              size="sm"
              onClick={() =>
                setSteps((current) => [...current, { channel_id: "", delay_seconds: "0" }])
              }
            >
              Add step
            </Button>
          </div>
        </div>

        {error !== null ? <Banner tone="error">{error}</Banner> : null}
        {notice !== null ? <Banner tone="ok">{notice}</Banner> : null}

        <div className="row">
          <Button type="submit" variant="primary" loading={busy} disabled={!ready}>
            Create policy
          </Button>
          <span className="field__hint">
            Steps fire in order; a resolved incident cancels the rest.
          </span>
        </div>
      </form>
    </Card>
  );
}

// ── deliveries ──────────────────────────────────────────────────────────────

const DELIVERY_TONE: Record<string, "ok" | "warn" | "bad" | "neutral"> = {
  sent: "ok",
  pending: "warn",
  sending: "warn",
  dead: "bad",
  cancelled: "neutral",
};

function DeliveriesTab() {
  const [incidentId, setIncidentId] = useState("");
  const [limit, setLimit] = useState("50");
  const [applied, setApplied] = useState({ incidentId: "", limit: 50 });

  const deliveries = useAsync(
    () =>
      alertsApi.deliveries({
        incidentId: applied.incidentId === "" ? undefined : applied.incidentId,
        limit: applied.limit,
      }),
    [applied],
  );

  const rows = deliveries.data ?? [];

  return (
    <div className="stack">
      {deliveries.error !== null ? (
        <Banner tone="error" onRetry={deliveries.reload}>
          {deliveries.error}
        </Banner>
      ) : null}

      <Card title="Delivery ledger">
        <form
          className="row"
          onSubmit={(event) => {
            event.preventDefault();
            setApplied({
              incidentId: incidentId.trim(),
              limit: Math.max(1, Math.min(200, Number(limit) || 50)),
            });
          }}
        >
          <div className="field" style={{ minWidth: 280 }}>
            <label className="field__label" htmlFor="delivery-incident">
              Incident id
            </label>
            <input
              id="delivery-incident"
              className="input"
              value={incidentId}
              onChange={(event) => setIncidentId(event.target.value)}
              placeholder="optional — filter to one incident"
            />
          </div>
          <div className="field" style={{ width: 120 }}>
            <label className="field__label" htmlFor="delivery-limit">
              Limit
            </label>
            <input
              id="delivery-limit"
              className="input"
              type="number"
              min={1}
              max={200}
              value={limit}
              onChange={(event) => setLimit(event.target.value)}
            />
          </div>
          <Button type="submit">Refresh</Button>
        </form>
      </Card>

      <Card title={`Deliveries (${rows.length})`} flush>
        {deliveries.loading && rows.length === 0 ? (
          <div className="row" style={{ justifyContent: "center", padding: 24 }}>
            <Spinner label="Loading deliveries" />
          </div>
        ) : rows.length === 0 ? (
          <EmptyState title="No deliveries recorded." hint="They appear when an incident opens." />
        ) : (
          <div className="table--scroll">
            <table className="table">
              <thead>
                <tr>
                  <th>#</th>
                  <th>Incident</th>
                  <th>Channel</th>
                  <th>Step</th>
                  <th>Status</th>
                  <th>Attempts</th>
                  <th>Due</th>
                  <th>Sent</th>
                  <th>Last error</th>
                </tr>
              </thead>
              <tbody>
                {rows.map((delivery) => (
                  <tr key={delivery.id}>
                    <td className="mono">{delivery.id}</td>
                    <td className="mono">{shortId(delivery.incident_id)}</td>
                    <td className="mono">{shortId(delivery.channel_id)}</td>
                    <td className="mono">{delivery.step_index}</td>
                    <td>
                      <Badge tone={DELIVERY_TONE[delivery.status] ?? "neutral"}>
                        {delivery.status}
                      </Badge>
                    </td>
                    <td className="mono">{delivery.attempts}</td>
                    <td className="field__hint">{formatTimestamp(delivery.due_at)}</td>
                    <td className="field__hint">
                      {delivery.sent_at ? formatTimestamp(delivery.sent_at) : "—"}
                    </td>
                    <td className="field__hint" title={delivery.last_error ?? ""}>
                      {delivery.last_error ? truncate(delivery.last_error, 60) : "—"}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </Card>
    </div>
  );
}

// ── connect ─────────────────────────────────────────────────────────────────

function ConnectTab({ onKeySaved }: { onKeySaved: () => void }) {
  return (
    <div className="stack">
      <Card title="API key">
        <div className="stack">
          <ApiKeyPrompt onSave={onKeySaved} />
          <dl className="kv">
            <dt>Storage</dt>
            <dd>This tab's session storage. Closing the tab forgets it.</dd>
            <dt>Scopes</dt>
            <dd>
              <code>ingest</code> posts probe results, <code>read</code> views data,{" "}
              <code>admin</code> changes configuration.
            </dd>
            <dt>Mint one</dt>
            <dd>
              <code>python -m incident_engine.cli create-key --name local</code>
            </dd>
            <dt>Why not here?</dt>
            <dd>
              There is deliberately no HTTP endpoint for key creation: a key that can be
              minted over the API is a key an attacker can mint.
            </dd>
          </dl>
        </div>
      </Card>
    </div>
  );
}

// ── helpers ─────────────────────────────────────────────────────────────────

function hostOf(url: string): string {
  try {
    return new URL(url).host;
  } catch {
    return url;
  }
}

function shortId(id: string): string {
  return id.length > 8 ? id.slice(0, 8) : id;
}

function truncate(value: string, max: number): string {
  return value.length > max ? `${value.slice(0, max - 1)}…` : value;
}