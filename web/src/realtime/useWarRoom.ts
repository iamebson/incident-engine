/**
 * The war-room WebSocket.
 *
 * Three behaviours matter here, and two of them are about restraint:
 *
 * * **It reconnects with backoff** — a war room is open for hours while deploys and
 *   incidents happen, and a dropped socket must not mean a dead page.
 * * **It stops on a rejected key.** The server closes with 1008 when the API key is
 *   invalid. Retrying that is a hot loop against the API hammering a 401, so the
 *   hook reports `unauthorized` and waits for the operator to fix the key.
 * * **It handles `resync`** — the server drops a consumer that cannot keep up. The
 *   caller refetches, because the dropped frames will not be re-sent.
 *
 * The WebSocket carries no resume protocol (ADR 0009), so a reconnect cannot
 * replay what it missed; the caller refetches on `live` for the same reason.
 */

import { useCallback, useEffect, useRef, useState } from "react";

import type { StreamEvent } from "../api/types";

export type WarRoomState = "idle" | "connecting" | "live" | "reconnecting" | "unauthorized";

export interface WarRoomOptions {
  enabled?: boolean;
  url: string;
  /** Test seam: jsdom has no WebSocket implementation. */
  createSocket?: (url: string) => WebSocket;
  pingIntervalMs?: number;
  maxBackoffMs?: number;
}

export interface WarRoom {
  state: WarRoomState;
  received: number;
  resyncs: number;
}

const CLOSE_POLICY_VIOLATION = 1008;

export function useWarRoom(
  onEvent: (event: StreamEvent) => void,
  options: WarRoomOptions,
): WarRoom {
  const {
    enabled = true,
    url,
    createSocket,
    pingIntervalMs = 25_000,
    maxBackoffMs = 15_000,
  } = options;

  const [state, setState] = useState<WarRoomState>(enabled ? "connecting" : "idle");
  const [received, setReceived] = useState(0);
  const [resyncs, setResyncs] = useState(0);

  const handlerRef = useRef(onEvent);
  handlerRef.current = onEvent;

  // The factory is read through a ref, not a dependency: a caller passing an
  // inline arrow would otherwise change identity on every render and tear the
  // socket down on each state update. The URL still reconnects, because changing
  // the key genuinely means a different socket.
  const factoryRef = useRef(createSocket);
  factoryRef.current = createSocket;

  const onResync = useCallback(() => setResyncs((count) => count + 1), []);

  useEffect(() => {
    if (!enabled) {
      setState("idle");
      return;
    }

    const factory = factoryRef.current ?? ((target: string) => new WebSocket(target));
    let socket: WebSocket | null = null;
    let disposed = false;
    let attempt = 0;
    let retryTimer: ReturnType<typeof setTimeout> | undefined;
    let pingTimer: ReturnType<typeof setInterval> | undefined;

    const clearPing = () => {
      if (pingTimer !== undefined) {
        clearInterval(pingTimer);
        pingTimer = undefined;
      }
    };

    const connect = () => {
      if (disposed) return;
      setState(attempt === 0 ? "connecting" : "reconnecting");

      const current = factory(url);
      socket = current;

      current.onopen = () => {
        if (disposed) return;
        attempt = 0;
        setState("live");
        clearPing();
        pingTimer = setInterval(() => {
          if (current.readyState === 1) current.send(JSON.stringify({ type: "ping" }));
        }, pingIntervalMs);
      };

      current.onmessage = (event: MessageEvent<string>) => {
        if (disposed) return;
        let message: unknown;
        try {
          message = JSON.parse(event.data);
        } catch {
          return;
        }
        if (!message || typeof message !== "object") return;
        const record = message as Record<string, unknown>;

        if (record["type"] === "resync") {
          onResync();
          return;
        }
        if (record["type"] === "hello" || record["type"] === "pong") return;
        if (typeof record["seq"] !== "number") return;

        setReceived((count) => count + 1);
        handlerRef.current(record as unknown as StreamEvent);
      };

      current.onclose = (event: CloseEvent) => {
        clearPing();
        if (disposed) return;
        if (event.code === CLOSE_POLICY_VIOLATION) {
          // A rejected key will never succeed on retry. Say so and stop.
          setState("unauthorized");
          return;
        }
        attempt += 1;
        setState("reconnecting");
        const delay = Math.min(maxBackoffMs, 500 * 2 ** Math.min(attempt, 5));
        retryTimer = setTimeout(connect, delay);
      };
    };

    connect();

    return () => {
      disposed = true;
      clearPing();
      if (retryTimer !== undefined) clearTimeout(retryTimer);
      const closing = socket;
      socket = null;
      if (closing) {
        closing.onclose = null;
        closing.onmessage = null;
        closing.onopen = null;
        closing.close();
      }
    };
  }, [enabled, url, pingIntervalMs, maxBackoffMs, onResync]);

  return { state, received, resyncs };
}