"""`python -m incident_engine.worker` entrypoint."""

from __future__ import annotations

from incident_engine.worker.runner import main

if __name__ == "__main__":
    raise SystemExit(main())
