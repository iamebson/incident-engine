import type { ReactNode } from "react";

/**
 * Label + control wrapper.
 *
 * `htmlFor` is required rather than optional: a form where clicking the label does
 * not focus the field is the most common small accessibility bug in admin UIs, and
 * making the prop mandatory means it cannot be forgotten.
 */
export function Field({
  label,
  htmlFor,
  hint,
  error,
  wide = false,
  children,
}: {
  label: string;
  htmlFor: string;
  hint?: string;
  error?: string;
  wide?: boolean;
  children: ReactNode;
}) {
  return (
    <div className={wide ? "field field--wide" : "field"}>
      <label className="field__label" htmlFor={htmlFor}>
        {label}
      </label>
      {children}
      {error ? (
        <span className="field__error" role="alert">
          {error}
        </span>
      ) : hint ? (
        <span className="field__hint">{hint}</span>
      ) : null}
    </div>
  );
}