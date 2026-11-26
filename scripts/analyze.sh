#!/usr/bin/env bash
# Nur die KI-Analyse offener inbox-Tage (z. B. Nachholen, wenn das Abo-Kontingent um 18 Uhr erschöpft war).
set -Eeuo pipefail
REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_DIR"
mkdir -p logs .cache
export PATH="$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin:$PATH"
exec 9>"$REPO_DIR/.cache/run.lock"
flock -w 1800 9 || { echo "Lock nicht erhalten – anderer Lauf aktiv?"; exit 1; }
# shellcheck disable=SC1091
source .venv/bin/activate
python -m ebay_scraper analyze
