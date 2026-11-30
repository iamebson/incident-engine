import "@testing-library/jest-dom/vitest";

import { cleanup } from "@testing-library/react";
import { afterEach } from "vitest";

// The pages keep the API key in session storage; a key leaking between tests would
// make "not connected" tests pass for the wrong reason.
afterEach(() => {
  cleanup();
  sessionStorage.clear();
});