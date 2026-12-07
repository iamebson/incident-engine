/** Deploys correlated with an incident.
 *
 * The question this answers is the first one an engineer asks: "did someone just
 * ship something?" A deploy that caused the incident and a deploy that landed
 * while it was open are both relevant, and both are listed.
 */

import type { Deploy, DeployStatus } from "../api/types";
import { Badge } from "./StatusBadge";
import { TimeAgo } from "./TimeAgo";
import { formatDuration } from "../lib/format";

const TONE: Record<DeployStatus, "ok" | "bad" | "warn" | "neutral"> = {
  succeeded: "ok",
  failed: "bad",
  started: "warn",
  cancelled: "neutral",
};

export function shortSha(sha: string): string {
  return sha.slice(0, 7);
}

export function DeployList({ deploys }: { deploys: readonly Deploy[] }) {
  if (deploys.length === 0) return null;

  return (
    <div className="deploys">
      <h3 className="field__label">Deploys</h3>
      <ul className="deploys__list">
        {deploys.map((deploy) => (
          <li className="deploys__item" key={deploy.id}>
            <Badge tone={TONE[deploy.status]}>{deploy.status}</Badge>
            <code title={deploy.sha}>{shortSha(deploy.sha)}</code>
            <span className="deploys__env">{deploy.environment}</span>
            <span className="field__hint">
              {deploy.service}
              {deploy.actor ? ` · ${deploy.actor}` : ""}
              {deploy.duration_seconds !== null
                ? ` · ${formatDuration(deploy.duration_seconds)}`
                : ""}
            </span>
            <span className="field__hint" style={{ marginLeft: "auto" }}>
              <TimeAgo iso={deploy.finished_at ?? deploy.started_at ?? deploy.created_at} />
            </span>
            {deploy.run_url ? (
              <a href={deploy.run_url} target="_blank" rel="noreferrer" className="field__hint">
                run
              </a>
            ) : null}
          </li>
        ))}
      </ul>
    </div>
  );
}