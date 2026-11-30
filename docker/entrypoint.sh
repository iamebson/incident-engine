#!/bin/sh
# Container entrypoint.
#
# Migrations are gated behind RUN_MIGRATIONS so that scaling the api service to
# N replicas does not mean N concurrent `alembic upgrade head` runs racing each
# other. In production (M9) migrations run as a separate one-off ECS task, not
# from the service entrypoint — that is what this flag is for.
set -eu

if [ "${RUN_MIGRATIONS:-0}" = "1" ]; then
    echo "entrypoint: applying migrations"
    python -m alembic upgrade head
    echo "entrypoint: ensuring partition window"
    python -m incident_engine.cli ensure-partitions
fi

exec "$@"
