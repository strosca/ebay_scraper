#!/usr/bin/env bash
# 18:00 – Angebote holen, in inbox/ + state/ schreiben, committen und pushen.
# Bricht bei jedem Fehler ab, bevor etwas committet wird.
set -Eeuo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_DIR"
mkdir -p logs .cache

log() { echo "$(date '+%F %T') [fetch_and_push] $*"; }
trap 'log "FEHLER (Zeile $LINENO, Exit $?) – Abbruch, nichts committet."; git reset -q -- inbox state gems rejected 2>/dev/null || true' ERR

# Nur ein Git-Lauf gleichzeitig (fetch und pull dürfen sich nicht überschneiden)
exec 9>"$REPO_DIR/.cache/git.lock"
flock -w 900 9 || { log "Lock nicht erhalten – anderer Lauf aktiv?"; exit 1; }

# shellcheck disable=SC1091
source .venv/bin/activate
TODAY="$(date +%F)"

log "Start ($TODAY)"
git pull --rebase --autostash --quiet

python -m ebay_scraper cleanup
python -m ebay_scraper fetch --date "$TODAY"

N="$(python -c "import json,sys; print(len(json.load(open(sys.argv[1], encoding='utf-8'))['candidates']))" "inbox/$TODAY/index.json")"

git add -A inbox state          # neue inbox, seen.json, tasks.json
git add -u gems rejected        # nur Löschungen alter Bilder (Aufräumregel)

if git diff --cached --quiet; then
    log "Keine Änderungen – nichts zu committen."
    exit 0
fi

git commit --quiet -m "inbox: $TODAY, $N Kandidaten"

if ! git push --quiet; then
    log "Push abgelehnt – hole Änderungen und versuche es erneut."
    git pull --rebase --quiet
    git push --quiet
fi
log "Fertig: $N Kandidaten gepusht."
