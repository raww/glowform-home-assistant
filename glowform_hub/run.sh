#!/usr/bin/with-contenv sh
# with-contenv hands the container's environment (including SUPERVISOR_TOKEN) to the hub under s6.
set -eu
exec python3 /app/hub.py
