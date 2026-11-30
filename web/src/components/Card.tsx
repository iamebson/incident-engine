import type { ReactNode } from "react";

export function Card({
  title,
  actions,
  children,
  flush = false,
  as: Tag = "section",
}: {
  title?: ReactNode;
  actions?: ReactNode;
  children: ReactNode;
  /** Drop the body padding for content that manages its own (lists, tables). */
  flush?: boolean;
  as?: "section" | "div" | "article";
}) {
  return (
    <Tag className="card">
      {(title || actions) && (
        <header className="card__header">
          {title ? <h2 className="card__title">{title}</h2> : null}
          {actions ? <div className="card__actions">{actions}</div> : null}
        </header>
      )}
      <div className={flush ? "card__body card__body--flush" : "card__body"}>{children}</div>
    </Tag>
  );
}

export function EmptyState({ title, hint }: { title: string; hint?: string }) {
  return (
    <div className="empty">
      <p>{title}</p>
      {hint ? <p className="field__hint">{hint}</p> : null}
    </div>
  );
}

export function Spinner({ label = "Loading" }: { label?: string }) {
  return <span className="spinner" role="status" aria-label={label} />;
}