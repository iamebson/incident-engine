import type { MonitorStatus } from "../api/types";
import { STATUS_LABEL, STATUS_TONE } from "../lib/format";

export function StatusBadge({ status }: { status: MonitorStatus }) {
  return (
    <span className={`badge badge--${STATUS_TONE[status]}`}>
      <span className="badge__dot" aria-hidden="true" />
      {STATUS_LABEL[status]}
    </span>
  );
}

export function Badge({
  tone = "neutral",
  children,
}: {
  tone?: "ok" | "warn" | "bad" | "neutral" | "accent";
  children: React.ReactNode;
}) {
  return <span className={`badge badge--${tone}`}>{children}</span>;
}