/**
 * The public status page, rendered against a stubbed API.
 *
 * This is the page an anonymous visitor sees, so the assertions are about what a
 * visitor must be able to learn: the headline status, per-component state, that
 * the uptime bars distinguish "no data" from "no outage", and the active incident.
 */

import { render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { PublicStatusPage } from "./PublicStatusPage";

const STATUS = {
  generated_at: "2026-11-30T12:00:00Z",
  overall_status: "down",
  monitors: [
    {
      id: "m1",
      name: "Checkout API",
      url: "https://api.example.com/healthz",
      status: "down",
      uptime_90d_pct: 99.42,
      last_check_at: "2026-11-30T11:59:00Z",
    },
    {
      id: "m2",
      name: "Website",
      url: "https://example.com/",
      status: "up",
      uptime_90d_pct: 100,
      last_check_at: "2026-11-30T11:59:30Z",
    },
  ],
  active_incidents: [
    {
      id: "i1",
      title: "Checkout errors",
      severity: "critical",
      status: "investigating",
      impact: "Card payments are failing for some customers.",
      opened_at: "2026-11-30T11:30:00Z",
      resolved_at: null,
      monitor_name: "Checkout API",
    },
  ],
};

const INCIDENTS = [
  {
    ...STATUS.active_incidents[0],
    updates: [
      {
        id: 1,
        status: "investigating",
        body: "We are looking into elevated error rates.",
        created_at: "2026-11-30T11:32:00Z",
      },
    ],
  },
  {
    id: "i2",
    title: "A resolved blip",
    severity: "minor",
    status: "resolved",
    impact: null,
    opened_at: "2026-11-20T10:00:00Z",
    resolved_at: "2026-11-20T10:20:00Z",
    monitor_name: null,
    updates: [],
  },
];

const UPTIME = {
  monitor_id: "m1",
  days: 3,
  window_start: "2026-11-28",
  window_end: "2026-11-30",
  uptime_pct: 99.42,
  series: [
    { date: "2026-11-28", total: 10, ok_count: 10, uptime_pct: 100 },
    { date: "2026-11-29", total: 0, ok_count: 0, uptime_pct: null },
    { date: "2026-11-30", total: 10, ok_count: 9, uptime_pct: 90 },
  ],
};

class FakeSource {
  static instances: FakeSource[] = [];
  private handlers = new Map<string, Set<(event: unknown) => void>>();

  constructor(readonly url: string) {
    FakeSource.instances.push(this);
  }

  addEventListener(type: string, handler: (event: unknown) => void): void {
    const set = this.handlers.get(type) ?? new Set();
    set.add(handler);
    this.handlers.set(type, set);
  }

  removeEventListener(type: string, handler: (event: unknown) => void): void {
    this.handlers.get(type)?.delete(handler);
  }

  close(): void {}

  emit(type: string): void {
    for (const handler of this.handlers.get(type) ?? []) handler({ type });
  }
}

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function stubApi(overrides: { status?: Response } = {}): void {
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes("/api/v1/public/status")) {
        return overrides.status ?? jsonResponse(STATUS);
      }
      if (url.includes("/api/v1/public/incidents")) return jsonResponse(INCIDENTS);
      if (url.includes("/uptime")) return jsonResponse(UPTIME);
      return jsonResponse({ detail: `unexpected ${url}` }, 404);
    }),
  );
}

beforeEach(() => {
  FakeSource.instances = [];
  vi.stubGlobal("EventSource", FakeSource);
});

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("PublicStatusPage", () => {
  it("leads with the worst component status, not the first one", async () => {
    stubApi();
    render(<PublicStatusPage />);

    expect(await screen.findByText("Active outage")).toBeInTheDocument();
    expect(screen.getByText("2 components monitored", { exact: false })).toBeInTheDocument();
  });

  it("lists every public component with its status and uptime", async () => {
    stubApi();
    render(<PublicStatusPage />);

    // Appears twice on purpose: as a component and as the incident's monitor.
    expect((await screen.findAllByText("Checkout API")).length).toBeGreaterThan(0);
    expect(screen.getByText("Website")).toBeInTheDocument();
    expect(screen.getByText("99.42%")).toBeInTheDocument();
    expect(screen.getByText("100.00%")).toBeInTheDocument();

    // Status labels come from the shared vocabulary, not from the raw enum.
    expect(screen.getByText("Major outage")).toBeInTheDocument();
    expect(screen.getAllByText("Operational").length).toBeGreaterThan(0);
  });

  it("marks a day with no samples as no-data rather than as an outage", async () => {
    stubApi();
    render(<PublicStatusPage />);

    const bars = await screen.findAllByRole("img", { name: "90-day daily uptime" });
    expect(bars.length).toBe(2);

    const first = bars[0];
    expect(first).toBeDefined();
    expect(within(first as HTMLElement).getAllByTitle(/no data|uptime/)).toHaveLength(3);
    // 2026-11-29 had zero samples: hatched, not red, not green.
    expect(within(first as HTMLElement).getByTitle("Nov 29: no data")).toBeInTheDocument();
  });

  it("shows the active incident with its severity and impact", async () => {
    stubApi();
    render(<PublicStatusPage />);

    expect(await screen.findByText("Checkout errors")).toBeInTheDocument();
    expect(screen.getByText("Critical")).toBeInTheDocument();
    expect(screen.getByText("Ongoing")).toBeInTheDocument();
    expect(
      screen.getByText("Card payments are failing for some customers."),
    ).toBeInTheDocument();
  });

  it("separates resolved history from what is happening now", async () => {
    stubApi();
    render(<PublicStatusPage />);

    expect(await screen.findByText("Past incidents")).toBeInTheDocument();
    expect(screen.getByText("A resolved blip")).toBeInTheDocument();
    expect(screen.getByText("Resolved")).toBeInTheDocument();
  });

  it("reports the stream as live once it connects", async () => {
    stubApi();
    render(<PublicStatusPage />);
    await screen.findByText("Active outage");

    expect(FakeSource.instances).toHaveLength(1);
    const source = FakeSource.instances[0];
    source?.emit("open");

    await waitFor(() => expect(screen.getByText("live")).toBeInTheDocument());
  });

  it("tells the visitor when the API cannot be reached, with a retry", async () => {
    stubApi({ status: jsonResponse({ detail: "upstream is down" }, 500) });
    render(<PublicStatusPage />);

    expect(await screen.findByRole("alert")).toHaveTextContent("upstream is down");
    expect(screen.getByRole("button", { name: "Retry" })).toBeInTheDocument();
  });

  it("describes how to read the data without the page", async () => {
    stubApi();
    render(<PublicStatusPage />);

    await screen.findAllByText("Checkout API");
    expect(screen.getByText("GET /api/v1/public/stream")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "/api/v1/public/status" })).toBeInTheDocument();
  });
});