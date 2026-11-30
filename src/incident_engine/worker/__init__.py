"""Background worker: claims due monitors, probes them, records the results.

Run with `python -m incident_engine.worker`. On the free tier this runs as a
second task inside the API container; under Docker Compose and on AWS it runs as
its own service. Both are the same code.
"""

from incident_engine.worker.runner import Worker, default_owner, main

__all__ = ["Worker", "default_owner", "main"]
