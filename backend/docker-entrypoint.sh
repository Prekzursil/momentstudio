#!/usr/bin/env bash
set -euo pipefail

# Build DATABASE_URL (postgresql+asyncpg) from its individual parts.
#
# Render Blueprints cannot combine values into one string, so a Render deployment passes
# DB_HOST, DB_PORT, DB_USER, DB_PASSWORD and DB_NAME separately. The application and
# Alembic expect the asyncpg scheme. This is a no-op when DATABASE_URL is already set,
# which is the case in every Compose stack in this repository.
compose_database_url() {
  if [ -n "${DATABASE_URL:-}" ]; then
    return 0
  fi
  if [ -z "${DB_HOST:-}" ] || [ -z "${DB_PORT:-}" ] || [ -z "${DB_USER:-}" ] ||
    [ -z "${DB_PASSWORD:-}" ] || [ -z "${DB_NAME:-}" ]; then
    return 0
  fi
  # The parts are percent-encoded so that a value containing special characters cannot
  # change the meaning of the URL.
  DATABASE_URL="$(python -c '
import os
from urllib.parse import quote


def part(name):
    return quote(os.environ[name], safe="")


print(
    "postgresql+asyncpg://{}:{}@{}:{}/{}".format(
        part("DB_USER"),
        part("DB_PASSWORD"),
        os.environ["DB_HOST"],
        os.environ["DB_PORT"],
        part("DB_NAME"),
    )
)
')"
  export DATABASE_URL
  echo "DATABASE_URL is built from the DB_* variables (host: ${DB_HOST})"
}

# Run the media worker in the same container as the API server (RUN_MEDIA_WORKER_IN_PROCESS=1).
#
# Render attaches a persistent disk to exactly one service, and the media worker must
# write to the same upload directories as the API, so on Render they cannot be the two
# services they are in infra/prod/docker-compose.yml. They stay separate processes with
# their own event loops, database connections and worker id; only the container is shared.
#
# The mode applies only when the command is the uvicorn server. Any other command
# (Alembic, app.cli, a shell) runs alone. Without the flag this script behaves exactly
# as it did before the flag existed: migrations, then exec the command.
# Requires bash 4.3+ for `wait -n`; the Debian-based image ships bash 5.
# The server's pid is `server_pid` on purpose. A name that starts with `api` and is set
# to an empty string reads as a key to the secrets gate (gitleaks, generic-api-key).
worker_pid=""
server_pid=""
shutting_down=0

# Forward a stop to both children. TERM is sent even after INT, because a non-interactive
# shell starts background jobs with SIGINT ignored and the worker installs no handler.
stop_children() {
  shutting_down=1
  [ -n "$worker_pid" ] && kill -TERM "$worker_pid" 2>/dev/null || true
  [ -n "$server_pid" ] && kill -TERM "$server_pid" 2>/dev/null || true
}

run_with_media_worker() {
  trap stop_children TERM INT

  python -m app.workers.media_worker &
  worker_pid=$!
  "$@" &
  server_pid=$!
  echo "Running the media worker (pid ${worker_pid}) in the same container as the API (pid ${server_pid})"
  # A stop signal may have arrived between installing the trap and starting both.
  [ "$shutting_down" = 0 ] || stop_children

  # Wait until both children are gone. `wait -n` returns as soon as either child exits
  # or a trapped signal arrives. A child that exits while no stop was requested takes
  # the other one down too: a dead media worker would otherwise go unnoticed, because
  # Render only checks that the API port accepts connections.
  local status=0 exit_code=0
  while kill -0 "$worker_pid" 2>/dev/null || kill -0 "$server_pid" 2>/dev/null; do
    status=0
    wait -n || status=$?
    if [ "$shutting_down" = 0 ] &&
      { ! kill -0 "$worker_pid" 2>/dev/null || ! kill -0 "$server_pid" 2>/dev/null; }; then
      # A server that stops on its own failed, even with status 0: never report success.
      [ "$status" -ne 0 ] || status=1
      exit_code=$status
      echo "The API server or the media worker exited unexpectedly (status ${status}); stopping the other" >&2
      stop_children
    fi
  done

  exit "$exit_code"
}

compose_database_url

echo "Applying database migrations"
if [ "${RUN_DB_MIGRATIONS:-1}" = "1" ]; then
  alembic upgrade head
else
  echo "Skipping database migrations (RUN_DB_MIGRATIONS=${RUN_DB_MIGRATIONS:-0})"
fi

if [ "${RUN_MEDIA_WORKER_IN_PROCESS:-0}" = "1" ] && [ "${1:-}" = "uvicorn" ]; then
  run_with_media_worker "$@"
fi

exec "$@"
