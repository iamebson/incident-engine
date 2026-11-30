/**
 * The SSE hook, driven by a fake EventSource.
 *
 * jsdom has no EventSource, so without a seam this logic would be untested — and
 * it is the logic that decides whether a phone that slept through an incident sees
 * it or not.
 */

import { act, renderHook } from "@testing-library/react";
import { beforeEach, describe, expect, it } from "vitest";

import type { StreamEvent } from "../api/types";
import { usePublicStream } from "./usePublicStream";

type Handler = (event: unknown) => void;

class FakeSource {
  static instances: FakeSource[] = [];

  readonly url: string;
  closed = false;
  private handlers = new Map<string, Set<Handler>>();

  constructor(url: string) {
    this.url = url;
    FakeSource.instances.push(this);
  }

  addEventListener(type: string, handler: Handler): void {
    const set = this.handlers.get(type) ?? new Set<Handler>();
    set.add(handler);
    this.handlers.set(type, set);
  }

  removeEventListener(type: string, handler: Handler): void {
    this.handlers.get(type)?.delete(handler);
  }

  close(): void {
    this.closed = true;
  }

  emit(type: string, event: Record<string, unknown> = {}): void {
    for (const handler of this.handlers.get(type) ?? []) {
      handler({ type, data: undefined, lastEventId: "", ...event });
    }
  }
}

function asEventSource(source: FakeSource): EventSource {
  return source as unknown as EventSource;
}

beforeEach(() => {
  FakeSource.instances = [];
});

describe("usePublicStream", () => {
  it("reports live once the stream opens", () => {
    const { result } = renderHook(() =>
      usePublicStream(() => undefined, { createSource: (url) => asEventSource(new FakeSource(url)) }),
    );

    expect(result.current.state).toBe("connecting");
    const source = FakeSource.instances[0];
    expect(source).toBeDefined();

    act(() => source?.emit("open"));
    expect(result.current.state).toBe("live");
  });

  it("parses a framed event into a typed payload and remembers the sequence", () => {
    const received: StreamEvent[] = [];
    const { result } = renderHook(() =>
      usePublicStream((event) => received.push(event), {
        createSource: (url) => asEventSource(new FakeSource(url)),
      }),
    );

    act(() =>
      FakeSource.instances[0]?.emit("IncidentOpened", {
        data: JSON.stringify({ title: "API is down" }),
        lastEventId: "42",
      }),
    );

    expect(received).toHaveLength(1);
    expect(received[0]).toMatchObject({
      seq: 42,
      type: "IncidentOpened",
      data: { title: "API is down" },
    });
    expect(result.current.lastEventId).toBe("42");
  });

  it("ignores a frame whose data is not JSON instead of crashing the stream", () => {
    const received: StreamEvent[] = [];
    renderHook(() =>
      usePublicStream((event) => received.push(event), {
        createSource: (url) => asEventSource(new FakeSource(url)),
      }),
    );

    act(() => FakeSource.instances[0]?.emit("IncidentOpened", { data: "{not json", lastEventId: "1" }));
    expect(received).toHaveLength(0);
  });

  it("surfaces a dropped connection as reconnecting, not as live", () => {
    const { result } = renderHook(() =>
      usePublicStream(() => undefined, { createSource: (url) => asEventSource(new FakeSource(url)) }),
    );

    act(() => FakeSource.instances[0]?.emit("open"));
    act(() => FakeSource.instances[0]?.emit("error"));
    expect(result.current.state).toBe("reconnecting");
  });

  it("counts resync frames so the page can refetch", () => {
    const { result } = renderHook(() =>
      usePublicStream(() => undefined, { createSource: (url) => asEventSource(new FakeSource(url)) }),
    );

    act(() => FakeSource.instances[0]?.emit("resync", { data: "{}" }));
    act(() => FakeSource.instances[0]?.emit("resync", { data: "{}" }));
    expect(result.current.resyncs).toBe(2);
  });

  it("closes the connection on unmount instead of leaking a subscriber", () => {
    const { unmount } = renderHook(() =>
      usePublicStream(() => undefined, { createSource: (url) => asEventSource(new FakeSource(url)) }),
    );

    const source = FakeSource.instances[0];
    unmount();
    expect(source?.closed).toBe(true);
  });

  it("opens nothing when disabled, so an unauthenticated page costs no connection", () => {
    renderHook(() =>
      usePublicStream(() => undefined, {
        enabled: false,
        createSource: (url) => asEventSource(new FakeSource(url)),
      }),
    );
    expect(FakeSource.instances).toHaveLength(0);
  });

  it("keeps using the newest callback without reopening the stream", () => {
    const seen: string[] = [];
    const { rerender } = renderHook(
      ({ tag }: { tag: string }) =>
        usePublicStream(() => seen.push(tag), {
          createSource: (url) => asEventSource(new FakeSource(url)),
        }),
      { initialProps: { tag: "first" } },
    );

    rerender({ tag: "second" });
    act(() =>
      FakeSource.instances[0]?.emit("IncidentUpdated", {
        data: JSON.stringify({ title: "x" }),
        lastEventId: "9",
      }),
    );

    expect(FakeSource.instances).toHaveLength(1);
    expect(seen).toEqual(["second"]);
  });
});