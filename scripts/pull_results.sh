#!/usr/bin/env bash
# 20:00 – Ergebnisse der KI holen und im Log zusammenfassen.
set -Eeuo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_DIR"
mkdir -p logs .cache

log() { echo "$(date '+%F %T') [pull_results] $*"; }
trap 'log "FEHLER (Zeile $LINENO, Exit $?)"' ERR

exec 9>"$REPO_DIR/.cache/git.lock"
flock -w 900 9 || { log "Lock nicht erhalten – anderer Lauf aktiv?"; exit 1; }

# shellcheck disable=SC1091
source .venv/bin/activate

BEFORE="$(git rev-parse HEAD)"
# --autostash: Änderungen aus der Weboberfläche (state/tasks.json) bleiben erhalten
git pull --rebase --autostash --quiet
AFTER="$(git rev-parse HEAD)"

if [ "$BEFORE" = "$AFTER" ]; then
    log "Keine neuen Commits."
    exit 0
fi

NEW_GEMS="$(git diff --name-only --diff-filter=AM "$BEFORE" "$AFTER" -- 'gems/*.json' || true)"
NEW_REJ="$(git diff --name-only --diff-filter=AM "$BEFORE" "$AFTER" -- 'rejected/*.json' | wc -l)"
log "Neu: $(echo "$NEW_GEMS" | grep -c . || true) gems-Datei(en), $NEW_REJ rejected-Datei(en)."

for f in $NEW_GEMS; do
    day="$(basename "$f" .json)"
    python -m ebay_scraper summary "$day"
    # Vertrag aus docs/WORKFLOW.md prüfen – Abweichungen nur melden, nicht abbrechen
    python scripts/validate_results.py "$day" || log "WARNUNG: KI-Ergebnis $day verletzt den Vertrag (siehe oben)."
done
log "Fertig."
