#!/bin/sh
# Startet als root, bereitet /data vor und wechselt dann zum unprivilegierten Benutzer "appuser".
set -e
if [ "$(id -u)" = "0" ]; then
  mkdir -p /data
  chown -R appuser:appuser /data
  exec setpriv --reuid=appuser --regid=appuser --init-groups "$@"
fi
exec "$@"
