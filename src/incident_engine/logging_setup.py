"""Structured logging setup.

Lives in its own module so the worker can configure logging without importing
`incident_engine.main`, which constructs the FastAPI app at import time. A worker
that boots a web application it will never serve is a strange thing to do.
"""

from __future__ import annotations

import logging

import structlog


def configure_logging(level: str) -> None:
    """Emit one JSON object per line, ready for CloudWatch/Loki ingestion."""
    logging.basicConfig(level=level, format="%(message)s")
    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso", utc=True),
            structlog.processors.StackInfoRenderer(),
            structlog.processors.format_exc_info,
            structlog.processors.JSONRenderer(),
        ],
        wrapper_class=structlog.make_filtering_bound_logger(
            getattr(logging, level.upper(), logging.INFO)
        ),
        cache_logger_on_first_use=True,
    )
