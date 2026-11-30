import { describe, expect, it } from "vitest";

import {
  durationBetween,
  formatDay,
  formatDuration,
  formatPercent,
  formatTimestamp,
  relativeTime,
  SEVERITY_TONE,
  STATUS_LABEL,
  STATUS_TONE,
  worstStatus,
} from "./format";

const NOW = Date.parse("2026-11-30T12:00:00Z");

describe("formatDuration", () => {
  it("uses the largest sensible unit", () => {
    expect(formatDuration(0)).toBe("0s");
    expect(formatDuration(59)).toBe("59s");
    expect(formatDuration(60)).toBe("1m");
    expect(formatDuration(3599)).toBe("59m");
    expect(formatDuration(3600)).toBe("1h");
    expect(formatDuration(3660)).toBe("1h 1m");
    expect(formatDuration(86_400)).toBe("1d");
    expect(formatDuration(90_000)).toBe("1d 1h");
  });

  it("never renders a negative or non-finite duration as a number", () => {
    expect(formatDuration(-5)).toBe("—");
    expect(formatDuration(Number.NaN)).toBe("—");
  });
});

describe("relativeTime", () => {
  it("clamps the present instead of saying 'in 3 seconds'", () => {
    expect(relativeTime("2026-11-30T12:00:05Z", NOW)).toBe("just now");
    expect(relativeTime("2026-11-30T11:59:30Z", NOW)).toBe("30s ago");
    expect(relativeTime("2026-11-30T11:30:00Z", NOW)).toBe("30m ago");
    expect(relativeTime("2026-11-30T09:00:00Z", NOW)).toBe("3h ago");
    expect(relativeTime("2026-11-25T12:00:00Z", NOW)).toBe("5d ago");
  });

  it("handles the absence of a timestamp", () => {
    expect(relativeTime(null, NOW)).toBe("never");
    expect(relativeTime("not-a-date", NOW)).toBe("unknown");
  });
});

describe("formatTimestamp", () => {
  it("renders a fixed UTC string, not a locale-dependent one", () => {
    expect(formatTimestamp("2026-11-30T14:05:00Z")).toBe("Nov 30, 14:05 UTC");
    expect(formatTimestamp("2026-01-02T00:00:00Z")).toBe("Jan 2, 00:00 UTC");
  });
});

describe("durationBetween", () => {
  it("uses the end when resolved and now when still open", () => {
    expect(durationBetween("2026-11-30T11:00:00Z", "2026-11-30T11:30:00Z")).toBe("30m");
    expect(durationBetween("2026-11-30T11:00:00Z", null, NOW)).toBe("1h");
  });
});

describe("percentages and days", () => {
  it("renders null as an explicit dash rather than 0 or 100", () => {
    expect(formatPercent(null)).toBe("—");
    expect(formatPercent(99.9876)).toBe("99.99%");
  });

  it("shortens a date for a bar tooltip", () => {
    expect(formatDay("2026-11-30")).toBe("Nov 30");
    expect(formatDay("2026-01-01")).toBe("Jan 1");
  });
});

describe("status helpers", () => {
  it("folds components into the worst status", () => {
    expect(worstStatus(["up", "up"])).toBe("up");
    expect(worstStatus(["up", "degraded"])).toBe("degraded");
    expect(worstStatus(["degraded", "down"])).toBe("down");
    expect(worstStatus(["unknown", "up"])).toBe("unknown");
  });

  it("treats an empty set as unknown, not as healthy", () => {
    expect(worstStatus([])).toBe("unknown");
  });

  it("has a label and a tone for every status", () => {
    for (const status of ["up", "degraded", "down", "unknown"] as const) {
      expect(STATUS_LABEL[status]).toBeTruthy();
      expect(STATUS_TONE[status]).toBeTruthy();
    }
  });

  it("tones a critical incident as bad and a minor one as warn", () => {
    expect(SEVERITY_TONE.critical).toBe("bad");
    expect(SEVERITY_TONE.major).toBe("bad");
    expect(SEVERITY_TONE.minor).toBe("warn");
  });
});