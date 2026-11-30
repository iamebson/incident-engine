/** Uptime history as one bar per day.
 *
 * The bars answer "has this been flaky?" at a glance, which a single percentage
 * cannot: 99.9% could be one long outage or a week of small ones. A day with no
 * samples renders as a hatched bar rather than green, because no data is not the
 * same as no outage.
 *
 * Accessibility note: 90 individually-announced bars is noise for a screen reader
 * and roughly doubles the page's DOM (Lighthouse flagged 923 elements). The strip
 * is exposed as a single image with a summary label describing the window; the
 * per-bar `title` remains for sighted mouse users.
 */

import type { PublicUptimeDay } from "../api/types";
import { formatDay, formatPercent } from "../lib/format";

function tone(pct: number | null): string {
  if (pct === null) return "empty";
  if (pct >= 99.5) return "ok";
  if (pct >= 95) return "warn";
  return "bad";
}

function describe(day: PublicUptimeDay): string {
  return day.uptime_pct === null
    ? `${formatDay(day.date)}: no data`
    : `${formatDay(day.date)}: ${formatPercent(day.uptime_pct)} uptime (${day.ok_count}/${day.total})`;
}

function summarise(series: readonly PublicUptimeDay[], label: string): string {
  const measured = series.filter((day) => day.uptime_pct !== null);
  const withData = measured.length;
  const missing = series.length - withData;
  const average =
    withData === 0
      ? null
      : measured.reduce((total, day) => total + (day.uptime_pct ?? 0), 0) / withData;
  const parts = [
    label,
    average === null ? "no data" : `${formatPercent(average)} average`,
    `${withData} of ${series.length} days with samples`,
  ];
  if (missing > 0) parts.push(`${missing} without`);
  return parts.join(", ");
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
      <div className="uptime__bars" role="img" aria-label={summarise(series, label)}>
        {series.map((day) => (
          <span
            key={day.date}
            className={`uptime__bar uptime__bar--${tone(day.uptime_pct)}`}
            title={describe(day)}
            aria-hidden="true"
          />
        ))}
      </div>
      {first && last ? (
        <div className="uptime__legend" aria-hidden="true">
          <span>{formatDay(first.date)}</span>
          <span>{label}</span>
          <span>Today</span>
        </div>
      ) : null}
    </div>
  );
}

/** Placeholder with the same geometry, so loading history cannot shift layout. */
export function UptimeBarsPlaceholder() {
  return (
    <div className="uptime">
      <div className="uptime__bars uptime__bars--loading" aria-hidden="true" />
      <div className="uptime__legend" aria-hidden="true">
        <span>&nbsp;</span>
        <span>loading history…</span>
        <span>&nbsp;</span>
      </div>
    </div>
  );
}