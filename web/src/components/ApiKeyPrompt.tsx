import { useState } from "react";

import { getApiKey, setApiKey } from "../api/client";
import { Button } from "./Button";
import { Field } from "./Field";

/**
 * Where an operator pastes their API key.
 *
 * The key is never displayed back after saving — not even masked — because a
 * masked field invites people to paste a screenshot of it. "Connected" plus a
 * Disconnect button is the information the operator actually needs.
 */
export function ApiKeyPrompt({ onSave }: { onSave?: () => void }) {
  const existing = getApiKey();
  const [value, setValue] = useState("");
  const [error, setError] = useState<string | null>(null);

  if (existing !== null) {
    return (
      <div className="row row--between">
        <span className="field__hint">
          Connected with a key ending <code>…{existing.slice(-4)}</code>
        </span>
        <Button
          size="sm"
          variant="ghost"
          onClick={() => {
            setApiKey(null);
            setValue("");
            onSave?.();
          }}
        >
          Disconnect
        </Button>
      </div>
    );
  }

  return (
    <form
      className="stack"
      onSubmit={(event) => {
        event.preventDefault();
        const trimmed = value.trim();
        if (!trimmed.startsWith("ie_")) {
          setError('An API key starts with "ie_".');
          return;
        }
        setError(null);
        setApiKey(trimmed);
        setValue("");
        onSave?.();
      }}
    >
      <Field
        label="API key"
        htmlFor="api-key"
        error={error ?? undefined}
        hint="Kept in this tab's session storage. Create one with: python -m incident_engine.cli create-key --name local"
      >
        <input
          id="api-key"
          className="input"
          type="password"
          autoComplete="off"
          spellCheck={false}
          placeholder="ie_…"
          value={value}
          onChange={(event) => setValue(event.target.value)}
        />
      </Field>
      <div className="row">
        <Button type="submit" variant="primary" disabled={value.trim() === ""}>
          Connect
        </Button>
      </div>
    </form>
  );
}