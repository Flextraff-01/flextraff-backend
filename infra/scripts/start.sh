#!/bin/sh
# Start the backend (Railway runs this via the Dockerfile CMD).
#
# --proxy-headers / --forwarded-allow-ips: trust X-Forwarded-For/Proto from the
# platform proxy so request.client.host is the real client IP (login lockout,
# audit) and redirects keep https (O2, S11).
# One worker: in-process rate limits and the WebSocket fan-out are per process.
set -eu
PORT="${PORT:-8001}"
FORWARDED_ALLOW_IPS="${FORWARDED_ALLOW_IPS:-*}"
exec uvicorn main:app \
    --host 0.0.0.0 \
    --port "$PORT" \
    --workers 1 \
    --proxy-headers \
    --forwarded-allow-ips "$FORWARDED_ALLOW_IPS" \
    --no-server-header
