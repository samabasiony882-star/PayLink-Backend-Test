#!/bin/sh
set -eu

if [ "${PAYLINK_RUN_MIGRATIONS:-true}" = "true" ]; then
  echo "Applying database migrations..."
  alembic upgrade head
fi

exec "$@"
