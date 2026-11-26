#!/usr/bin/env python3
"""Prüft die KI-Ergebnisse eines Tages – Aufruf: python3 scripts/validate_results.py 2026-11-25 [--all]

Nur Standardbibliothek; die Logik steht in ebay_scraper/validate.py.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ebay_scraper.validate import main  # noqa: E402

sys.exit(main(sys.argv[1:]))
