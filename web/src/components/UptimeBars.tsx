/** Uptime history as one bar per day.
 *
 * The bars answer "has this been flaky?" at a glance, which a single percentage
 * cannot: 99.9% could be one long outage or a week of small ones. A day with no
 * samples renders as a hatched bar rather than green, because no data is not the
 * same as no outage.
 */

import type { PublicUptimeDay } from "../api/types";
import { formatDay, formatPercent } from "../lib/format";

function tone(pct: number | null): string {
  if (pct === null) return "empty";
  if (pct >= 99.5) return "ok";
  if (pct >= 95) return "warn";
  return "bad";
}

export function UptimeBars({
  series,
  label = "Daily uptime",
}: {
  series: readonly PublicUptimeDay[];
  label?: string;
}) {
  if (series.length === 0) return null;

  const first = series[0];
  const last = series[series.length - 1];

  return (
    <div className="uptime">
      <div className="uptime__bars" role="img" aria-label={label}>
        {series.map((day) => {
          const description =
            day.uptime_pct === null
              ? `${formatDay(day.date)}: no data`
              : `${formatDay(day.date)}: ${formatPercent(day.uptime_pct)} uptime (${day.ok_count}/${day.total})`;
          return (
            <span
              key={day.date}
              className={`uptime__bar uptime__bar--${tone(day.uptime_pct)}`}
              title={description}
            >
              <span className="sr-only">{description}</span>
            </span>
          );
        })}
      </div>
      {first && last ? (
        <div className="uptime__legend">
          <span>{formatDay(first.date)}</span>
          <span>{label}</span>
          <span>Today</span>
        </div>
      ) : null}
    </div>
  );
}