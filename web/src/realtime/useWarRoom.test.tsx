/**
 * The war-room socket, driven by a fake WebSocket.
 *
 * The behaviours worth testing are the ones that decide whether an operator sees a
 * live incident or a silently dead page: reconnect with backoff, and *not*
 * reconnecting against a rejected key (which would be a hot loop against the API).
 */

import { act, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { StreamEvent } from "../api/types";
import { useWarRoom } from "./useWarRoom";

class FakeSocket {
  static instances: FakeSocket[] = [];

  readonly url: string;
  readyState = 0;
  sent: string[] = [];
  onopen: ((event: unknown) => void) | null = null;
  onmessage: ((event: unknown) => void) | null = null;
  onclose: ((event: unknown) => void) | null = null;
  onerror: ((event: unknown) => void) | null = null;

  constructor(url: string) {
    this.url = url;
    FakeSocket.instances.push(this);
  }

  send(data: string): void {
    this.sent.push(data);
  }

  close(): void {
    this.readyState = 3;
  }

  open(): void {
    this.readyState = 1;
    this.onopen?.({});
  }

  message(payload: unknown): void {
    this.onmessage?.({ data: JSON.stringify(payload) });
  }

  shutdown(code: number): void {
    this.readyState = 3;
    this.onclose?.({ code });
  }
}

function asWebSocket(socket: FakeSocket): WebSocket {
  return socket as unknown as WebSocket;
}

const URL_UNDER_TEST = "/api/v1/ws?api_key=ie_test";

beforeEach(() => {
  FakeSocket.instances = [];
  vi.useFakeTimers();
});

afterEach(() => {
  vi.useRealTimers();
});

describe("useWarRoom", () => {
  it("becomes live on open and treats hello as protocol, not data", () => {
    const events: StreamEvent[] = [];
    const { result } = renderHook(() =>
      useWarRoom((event) => events.push(event), {
        url: URL_UNDER_TEST,
        createSocket: (url) => asWebSocket(new FakeSocket(url)),
      }),
    );

    const socket = FakeSocket.instances[0];
    expect(socket).toBeDefined();
    expect(result.current.state).toBe("connecting");

    act(() => socket?.open());
    expect(result.current.state).toBe("live");

    act(() =>
      socket?.message({ type: "hello", at: "2026-11-30T12:00:00Z", channel: "status" }),
    );
    act(() => socket?.message({ type: "pong" }));

    expect(events).toHaveLength(0);
    expect(result.current.received).toBe(0);
  });

  it("delivers event frames and counts them", () => {
    const events: StreamEvent[] = [];
    const { result } = renderHook(() =>
      useWarRoom((event) => events.push(event), {
        url: URL_UNDER_TEST,
        createSocket: (url) => asWebSocket(new FakeSocket(url)),
      }),
    );

    const socket = FakeSocket.instances[0];
    act(() => socket?.open());
    act(() => socket?.message({ seq: 11, type: "IncidentOpened", data: { title: "Down" } }));

    expect(events).toHaveLength(1);
    expect(events[0]).toMatchObject({ seq: 11, type: "IncidentOpened" });
    expect(result.current.received).toBe(1);
  });

  it("pings on an interval to keep the connection alive through proxies", () => {
    renderHook(() =>
      useWarRoom(() => undefined, {
        url: URL_UNDER_TEST,
        createSocket: (url) => asWebSocket(new FakeSocket(url)),
      }),
    );

    const socket = FakeSocket.instances[0];
    act(() => socket?.open());
    act(() => vi.advanceTimersByTime(25_000));

    expect(socket?.sent).toContain(JSON.stringify({ type: "ping" }));
  });

  it("reconnects with backoff after an unexpected close", () => {
    const { result } = renderHook(() =>
      useWarRoom(() => undefined, {
        url: URL_UNDER_TEST,
        createSocket: (url) => asWebSocket(new FakeSocket(url)),
      }),
    );

    act(() => FakeSocket.instances[0]?.open());
    act(() => FakeSocket.instances[0]?.shutdown(1006));

    expect(result.current.state).toBe("reconnecting");
    expect(FakeSocket.instances).toHaveLength(1);

    // Backoff, not a hot loop: the first retry is ~1s (500ms * 2^1), not immediate.
    act(() => vi.advanceTimersByTime(400));
    expect(FakeSocket.instances).toHaveLength(1);

    act(() => vi.advanceTimersByTime(700));
    expect(FakeSocket.instances).toHaveLength(2);
  });

  it("stops instead of retrying when the key is rejected", () => {
    const { result } = renderHook(() =>
      useWarRoom(() => undefined, {
        url: URL_UNDER_TEST,
        createSocket: (url) => asWebSocket(new FakeSocket(url)),
      }),
    );

    act(() => FakeSocket.instances[0]?.shutdown(1008));
    expect(result.current.state).toBe("unauthorized");

    act(() => vi.advanceTimersByTime(60_000));
    expect(FakeSocket.instances).toHaveLength(1);
  });

  it("counts resync frames and does not treat them as an event", () => {
    const events: StreamEvent[] = [];
    const { result } = renderHook(() =>
      useWarRoom((event) => events.push(event), {
        url: URL_UNDER_TEST,
        createSocket: (url) => asWebSocket(new FakeSocket(url)),
      }),
    );

    act(() => FakeSocket.instances[0]?.message({ type: "resync", reason: "slow consumer" }));

    expect(result.current.resyncs).toBe(1);
    expect(events).toHaveLength(0);
  });

  it("connects nothing when disabled (no key yet)", () => {
    renderHook(() =>
      useWarRoom(() => undefined, {
        enabled: false,
        url: URL_UNDER_TEST,
        createSocket: (url) => asWebSocket(new FakeSocket(url)),
      }),
    );

    expect(FakeSocket.instances).toHaveLength(0);
  });

  it("closes the socket on unmount", () => {
    const { unmount } = renderHook(() =>
      useWarRoom(() => undefined, {
        url: URL_UNDER_TEST,
        createSocket: (url) => asWebSocket(new FakeSocket(url)),
      }),
    );

    const socket = FakeSocket.instances[0];
    unmount();

    expect(socket?.readyState).toBe(3);
  });
});