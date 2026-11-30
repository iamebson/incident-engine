import { StrictMode } from "react";
import { createRoot } from "react-dom/client";

import App from "./App";
import "./styles.css";

const container = document.getElementById("root");
if (!container) throw new Error("#root is missing from index.html");

// StrictMode double-invokes effects in development, which is a feature here: it
// catches a stream or socket that leaks its cleanup before it reaches production.
createRoot(container).render(
  <StrictMode>
    <App />
  </StrictMode>,
);