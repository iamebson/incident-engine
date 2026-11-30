export type LiveState = "connecting" | "live" | "reconnecting" | "unauthorized" | "idle" | "error";

const LABEL: Record<LiveState, string> = {
  connecting: "connecting",
  live: "live",
  reconnecting: "reconnecting",
  unauthorized: "key rejected",
  idle: "offline",
  error: "offline",
};

export function LiveIndicator({ state, label }: { state: LiveState; label?: string }) {
  return (
    <span className={`live live--${state}`} role="status" aria-live="polite">
      <span className="live__dot" aria-hidden="true" />
      {label ?? LABEL[state]}
    </span>
  );
}