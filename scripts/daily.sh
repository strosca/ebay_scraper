#!/usr/bin/env bash
# Täglicher Lauf (Cron 18:00): aufräumen → Angebote abrufen → Claude analysiert → prüfen → inbox aufräumen.
# Alles lokal auf dem Thin Client, kein GitHub. Bei Fehlern meldet das Programm sich selbst (Log + optional ntfy).
set -Eeuo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_DIR"
mkdir -p logs .cache
# Cron hat einen minimalen PATH – die Claude-CLI liegt meist in ~/.local/bin
export PATH="$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin:$PATH"

log() { echo "$(date '+%F %T') [daily] $*"; }

# Nie zwei Läufe gleichzeitig (z. B. Handstart während des Cron-Laufs)
exec 9>"$REPO_DIR/.cache/run.lock"
flock -w 1800 9 || { log "Lock nicht erhalten – anderer Lauf aktiv?"; exit 1; }

# shellcheck disable=SC1091
source .venv/bin/activate

log "Start"
python -m ebay_scraper cleanup
if ! python -m ebay_scraper fetch; then
    log "Abruf fehlgeschlagen – versuche trotzdem, offene Tage zu analysieren."
fi
# analysiert alle offenen inbox-Tage (auch liegengebliebene vom Vortag)
python -m ebay_scraper analyze
log "Fertig"
