/**
 * The public status stream (SSE).
 *
 * `EventSource` already does the hard part: it reconnects on its own and replays
 * the browser's `Last-Event-ID` automatically, which is exactly the resume
 * contract the server implements. Reimplementing that with `fetch` and a manual
 * retry loop would be more code and fewer guarantees, so this hook mostly maps
 * the browser's states onto something a page can render.
 *
 * The one thing it must handle is `resync`: the server drops a slow consumer
 * rather than buffering without limit. When that happens the client reconnects
 * and refetches, because replay may have a gap.
 */

import { useCallback, useEffect, useRef, useState } from "react";

import type { StreamEvent } from "../api/types";

export type StreamState = "connecting" | "live" | "reconnecting";

export interface PublicStreamOptions {
  enabled?: boolean;
  url?: string;
  /** Test seam: jsdom has no EventSource. */
  createSource?: (url: string) => EventSource;
}

export interface PublicStream {
  state: StreamState;
  lastEventId: string | null;
  resyncs: number;
}

const EVENT_TYPES = [
  "IncidentOpened",
  "IncidentUpdated",
  "IncidentAcknowledged",
  "IncidentResolved",
] as const;

export function usePublicStream(
  onEvent: (event: StreamEvent) => void,
  options: PublicStreamOptions = {},
): PublicStream {
  const { enabled = true, url = "/api/v1/public/stream", createSource } = options;

  const [state, setState] = useState<StreamState>("connecting");
  const [lastEventId, setLastEventId] = useState<string | null>(null);
  const [resyncs, setResyncs] = useState(0);

  // Keep the latest callback without re-opening the connection on every render.
  const handlerRef = useRef(onEvent);
  handlerRef.current = onEvent;

  // Same reasoning as the war-room socket: an inline factory must not count as a
  // reason to reconnect.
  const factoryRef = useRef(createSource);
  factoryRef.current = createSource;

  const onResync = useCallback(() => setResyncs((count) => count + 1), []);

  useEffect(() => {
    if (!enabled) return;

    const factory = factoryRef.current ?? ((target: string) => new EventSource(target));
    const source = factory(url);
    let disposed = false;

    const handleOpen = () => {
      if (!disposed) setState("live");
    };
    const handleError = () => {
      // EventSource retries by itself; surfacing "reconnecting" is honest about
      // the gap without tearing down a connection that is already recovering.
      if (!disposed) setState("reconnecting");
    };
    const handleMessage = (event: MessageEvent<string>) => {
      if (disposed) return;
      if (event.lastEventId) setLastEventId(event.lastEventId);
      let parsed: unknown;
      try {
        parsed = JSON.parse(event.data);
      } catch {
        return;
      }
      const seq = Number(event.lastEventId);
      handlerRef.current({
        seq: Number.isFinite(seq) ? seq : 0,
        type: (event as MessageEvent<string> & { type: string }).type,
        data: (parsed ?? {}) as Record<string, unknown>,
      });
    };
    const handleResync = () => {
      if (disposed) return;
      onResync();
    };

    source.addEventListener("open", handleOpen);
    source.addEventListener("error", handleError);
    source.addEventListener("resync", handleResync);
    for (const type of EVENT_TYPES) {
      source.addEventListener(type, handleMessage as EventListener);
    }

    return () => {
      disposed = true;
      source.removeEventListener("open", handleOpen);
      source.removeEventListener("error", handleError);
      source.removeEventListener("resync", handleResync);
      for (const type of EVENT_TYPES) {
        source.removeEventListener(type, handleMessage as EventListener);
      }
      source.close();
    };
  }, [enabled, url, onResync]);

  return { state, lastEventId, resyncs };
}