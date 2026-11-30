import type { IncidentStatus } from "../api/types";
import { INCIDENT_STATUS_LABEL } from "../lib/format";

export interface TimelineEntry {
  id: number | string;
  status: IncidentStatus;
  body: string;
  created_at: string;
  /** Internal notes exist in the data but must never be rendered publicly. */
  is_public?: boolean;
}

export function IncidentTimeline({
  updates,
  emptyLabel = "No updates yet.",
}: {
  updates: readonly TimelineEntry[];
  emptyLabel?: string;
}) {
  if (updates.length === 0) {
    return <p className="field__hint">{emptyLabel}</p>;
  }

  return (
    <ol className="timeline">
      {updates.map((update) => (
        <li className="timeline__item" key={update.id}>
          <div className="timeline__head">
            <strong>{INCIDENT_STATUS_LABEL[update.status] ?? update.status}</strong>
            {update.is_public === false ? <span className="badge badge--neutral">internal</span> : null}
            <span>·</span>
            <time dateTime={update.created_at}>{formatWhen(update.created_at)}</time>
          </div>
          <p className="timeline__body">{update.body}</p>
        </li>
      ))}
    </ol>
  );
}

function formatWhen(iso: string): string {
  const parsed = new Date(iso);
  if (Number.isNaN(parsed.getTime())) return iso;
  // Operator-facing: absolute UTC timestamps beat "23m ago" when correlating with
  // logs and deploys.
  return parsed.toISOString().replace("T", " ").slice(0, 16) + " UTC";
}