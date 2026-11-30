import { useEffect, useState } from "react";

import { relativeTime } from "../lib/format";

/** A timestamp that keeps itself honest.
 *
 * Every rendered time re-computes from a shared ticker every 15 seconds, so
 * "2m ago" does not silently become a lie on a page left open overnight — which
 * is exactly how a war room is used.
 */
export function TimeAgo({
  iso,
  fallback = "never",
}: {
  iso: string | null;
  fallback?: string;
}) {
  const [, setTick] = useState(0);

  useEffect(() => {
    const timer = setInterval(() => setTick((value) => value + 1), 15_000);
    return () => clearInterval(timer);
  }, []);

  if (!iso) return <time>{fallback}</time>;

  const parsed = Date.parse(iso);
  if (Number.isNaN(parsed)) return <time>{fallback}</time>;

  return (
    <time dateTime={iso} title={iso}>
      {relativeTime(iso)}
    </time>
  );
}