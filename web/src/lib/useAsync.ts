/**
 * The only data-fetching primitive in the app.
 *
 * Every page has the same four states — loading, data, error, refetch — and
 * getting them right per page is where inconsistent UIs come from. This keeps the
 * state machine in one place and out of the components.
 *
 * It is deliberately not React Query: the app has no cache to invalidate, no
 * pagination to coordinate, and no request dedup worth the dependency. A
 * generation counter is enough to stop a slow response overwriting a newer one.
 */

import { useCallback, useEffect, useRef, useState } from "react";

import { ApiError } from "../api/client";

export interface AsyncState<T> {
  data: T | null;
  error: string | null;
  loading: boolean;
  /** True while a refetch is running and there is already data to show. */
  refreshing: boolean;
  reload: () => void;
}

export function messageOf(error: unknown): string {
  if (error instanceof ApiError) return error.message;
  if (error instanceof Error) return error.message;
  return String(error);
}

export function useAsync<T>(load: () => Promise<T>, deps: readonly unknown[]): AsyncState<T> {
  const [data, setData] = useState<T | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [refreshing, setRefreshing] = useState(false);
  const [nonce, setNonce] = useState(0);

  const loadRef = useRef(load);
  loadRef.current = load;

  // Bumped on every run; a response from an older run is dropped.
  const generation = useRef(0);

  useEffect(() => {
    const current = ++generation.current;
    setError(null);
    setRefreshing(true);

    loadRef.current().then(
      (result) => {
        if (current !== generation.current) return;
        setData(result);
        setLoading(false);
        setRefreshing(false);
      },
      (failure: unknown) => {
        if (current !== generation.current) return;
        setError(messageOf(failure));
        setLoading(false);
        setRefreshing(false);
      },
    );
    // `deps` is the caller's explicit dependency list; `nonce` forces a refetch.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [...deps, nonce]);

  const reload = useCallback(() => setNonce((value) => value + 1), []);

  return { data, error, loading, refreshing, reload };
}