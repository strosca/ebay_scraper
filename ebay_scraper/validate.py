"""Prüft die KI-Ergebnisse eines Tages gegen den Vertrag in docs/WORKFLOW.md.

Nur Standardbibliothek – Claude ruft es während der Analyse über scripts/validate_results.py auf
(``python3 scripts/validate_results.py 2026-11-25``), ``ebay_scraper analyze`` nutzt es danach erneut.
"""

from __future__ import annotations

import json
import re
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PREVIEW_RE = re.compile(r"^img_\d{2}\.jpg$")
VERDICTS = {"kaufen", "beobachten"}
RATINGS = {"good", "ok", "bad", "neutral"}
CATEGORIES = {"technik", "fake", "preis", "zustand", "verkaeufer", "sonstiges", "smart"}
GEM_REQUIRED = ("search_id", "rank", "legacy_item_id", "title", "ebay_url", "total_eur", "verdict", "score",
                "reasoning", "attributes")
REJ_REQUIRED = ("legacy_item_id", "search_id", "title", "total_eur", "category", "reason")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _load(path: Path, errors: list[str], root: Path = ROOT) -> dict | None:
    rel = path.relative_to(root).as_posix()
    if not path.exists():
        errors.append(f"{rel} fehlt")
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        errors.append(f"{rel} ist kein gültiges JSON: {exc}")
        return None
    if not isinstance(data, dict) or not isinstance(data.get("items"), list):
        errors.append(f"{rel}: Objekt mit Liste 'items' erwartet")
        return None
    return data


def _check_attributes(attrs: object, where: str, errors: list[str]) -> None:
    if not isinstance(attrs, list):
        errors.append(f"{where}: 'attributes' muss eine Liste sein")
        return
    for i, a in enumerate(attrs):
        if not isinstance(a, dict) or not a.get("label") or a.get("value") in (None, ""):
            errors.append(f"{where}: attributes[{i}] braucht 'label' und 'value'")
        elif a.get("rating", "neutral") not in RATINGS:
            errors.append(f"{where}: attributes[{i}].rating muss eines von {sorted(RATINGS)} sein")


def validate_day(day: str, root: Path = ROOT) -> list[str]:
    errors: list[str] = []
    gems = _load(root / "gems" / f"{day}.json", errors, root)
    rejected = _load(root / "rejected" / f"{day}.json", errors, root)
    if not (root / "gems" / f"{day}.md").exists():
        errors.append(f"gems/{day}.md fehlt")

    index_path = root / "inbox" / day / "index.json"
    index = json.loads(index_path.read_text(encoding="utf-8")) if index_path.exists() else None
    max_rank = int((index or {}).get("max_ranking_per_task") or 25)

    seen: dict[str, str] = {}
    if gems:
        ranks: dict[str, list[int]] = defaultdict(list)
        for i, g in enumerate(gems["items"]):
            where = f"gems/{day}.json items[{i}]"
            missing = [k for k in GEM_REQUIRED if k not in g or g[k] in (None, "")]
            if missing:
                errors.append(f"{where}: Pflichtfelder fehlen: {', '.join(missing)}")
                continue
            if g["verdict"] not in VERDICTS:
                errors.append(f"{where}: verdict muss 'kaufen' oder 'beobachten' sein")
            if not isinstance(g["score"], (int, float)) or not 0 <= g["score"] <= 100:
                errors.append(f"{where}: score muss 0–100 sein")
            if not isinstance(g["rank"], int):
                errors.append(f"{where}: rank muss eine ganze Zahl sein")
            else:
                ranks[str(g["search_id"])].append(g["rank"])
            _check_attributes(g["attributes"], where, errors)
            preview = g.get("preview_image")
            if preview is not None:
                if not isinstance(preview, str) or not PREVIEW_RE.match(preview):
                    errors.append(f"{where}: preview_image muss ein Dateiname wie 'img_02.jpg' sein")
                elif index is not None and not (root / "inbox" / day / str(g["legacy_item_id"]) / preview).exists():
                    errors.append(f"{where}: preview_image {preview} gibt es in inbox/{day}/{g['legacy_item_id']}/ nicht")
            up = g.get("unit_price")
            if up is not None and not (isinstance(up, dict) and "value" in up and up.get("unit")):
                errors.append(f"{where}: unit_price muss null oder {{value, unit}} sein")
            lid = str(g["legacy_item_id"])
            if lid in seen:
                errors.append(f"{where}: Artikel {lid} doppelt (auch in {seen[lid]})")
            seen[lid] = "gems"
        for sid, rs in ranks.items():
            if sorted(rs) != list(range(1, len(rs) + 1)):
                errors.append(f"gems/{day}.json: Ränge für '{sid}' müssen 1..{len(rs)} ohne Lücken sein, sind {sorted(rs)}")
            if len(rs) > max_rank:
                errors.append(f"gems/{day}.json: '{sid}' hat {len(rs)} Einträge, erlaubt sind {max_rank}")
    if rejected:
        for i, r in enumerate(rejected["items"]):
            where = f"rejected/{day}.json items[{i}]"
            missing = [k for k in REJ_REQUIRED if k not in r or r[k] in (None, "")]
            if missing:
                errors.append(f"{where}: Pflichtfelder fehlen: {', '.join(missing)}")
                continue
            if r["category"] not in CATEGORIES:
                errors.append(f"{where}: category muss eines von {sorted(CATEGORIES - {'smart'})} sein")
            if "attributes" in r:
                _check_attributes(r["attributes"], where, errors)
            lid = str(r["legacy_item_id"])
            if lid in seen:
                errors.append(f"{where}: Artikel {lid} doppelt (auch in {seen[lid]})")
            seen[lid] = "rejected"

    if index is not None:
        expected = {str(c["legacy_item_id"]) for c in index.get("candidates", [])}
        missing = sorted(expected - set(seen))
        extra = sorted(set(seen) - expected)
        if missing:
            errors.append(f"{len(missing)} Kandidat(en) aus inbox/{day} fehlen in gems/rejected: {', '.join(missing[:10])}")
        if extra:
            errors.append(f"{len(extra)} Artikel stehen in gems/rejected, aber nicht in inbox/{day}: {', '.join(extra[:10])}")
    return errors


def main(argv: list[str]) -> int:
    if not argv or argv == ["-h"] or argv == ["--help"]:
        print(__doc__)
        return 0
    if argv == ["--all"]:
        days = sorted({p.stem for p in (ROOT / "gems").glob("*.json") if DATE_RE.match(p.stem)})
    else:
        days = argv
    failed = False
    for day in days:
        if not DATE_RE.match(day):
            print(f"[FEHLER] '{day}' ist kein Datum (JJJJ-MM-TT)")
            failed = True
            continue
        errors = validate_day(day)
        if errors:
            failed = True
            print(f"[FEHLER] {day}: {len(errors)} Problem(e)")
            for e in errors:
                print(f"  - {e}")
        else:
            print(f"[OK]     {day}")
    return 1 if failed else 0
