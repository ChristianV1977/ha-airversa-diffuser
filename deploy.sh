#!/usr/bin/env bash
# Deployt den Fork nach HA (kein HA-Neustart, den macht der Koordinator). Abbruch bei jedem Fehler.
set -euo pipefail
cd "$(dirname "$0")"
SRC=custom_components/airversa_diffuser
DST=/mnt/homeassistant/custom_components/airversa_diffuser
BK=/mnt/homeassistant/claude_files/backups/airversa-deploy-$(date +%Y%m%d-%H%M)

pyflakes "$SRC" tests                 # undefinierte Namen/Importe (Lehre 29.11.)
python3 -I tests/test_protocol.py >/dev/null
python3 -I tests/test_diffuser.py | tail -1   # importiert jedes Modul mit Stubs, dann Logiktests

if [ -d "$DST" ]; then mkdir -p "$BK" && cp -a "$DST" "$BK/" && echo "Backup: $BK"; fi
mkdir -p "$DST"
rsync -a --delete --exclude __pycache__ "$SRC"/ "$DST"/
diff -r -x __pycache__ "$SRC" "$DST" && echo "Deploy ok. Rollback: rsync -a --delete $BK/airversa_diffuser/ $DST/. Danach HA-Neustart."
