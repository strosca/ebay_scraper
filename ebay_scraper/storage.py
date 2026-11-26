"""Dateiablage: state/seen.json, rejected-Index, atomares Schreiben der inbox, Aufräumen."""

from __future__ import annotations

import logging
import os
import re
import shutil
import time
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any, Callable

from .jsonio import read_json, write_json

log = logging.getLogger(__name__)

DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".gif"}
HISTORY_LIMIT = 90


def parse_day(name: str) -> date | None:
    if not DATE_RE.match(name):
        return None
    try:
        return date.fromisoformat(name)
    except ValueError:
        return None


# --------------------------------------------------------------------------- seen.json


class SeenStore:
    """Merkt sich je Artikel first_seen, letzte Preise und ein paar Anzeigedaten."""

    def __init__(self, path: Path):
        self.path = path
        data = read_json(path, default={}) or {}
        self.items: dict[str, dict[str, Any]] = data.get("items", {}) if isinstance(data, dict) else {}

    def get(self, legacy_id: str) -> dict[str, Any] | None:
        return self.items.get(legacy_id)

    def first_seen(self, legacy_id: str, today: str) -> str:
        entry = self.items.get(legacy_id)
        return entry["first_seen"] if entry and entry.get("first_seen") else today

    def history_with(self, legacy_id: str, today: str, total: float | None) -> list[dict[str, Any]]:
        """Preisverlauf inkl. heutigem Wert (ein Eintrag pro Tag)."""
        entry = self.items.get(legacy_id) or {}
        history = [h for h in entry.get("history", []) if h.get("date") != today]
        if total is not None:
            history.append({"date": today, "total_eur": total})
        return history[-HISTORY_LIMIT:]

    def record(self, item: dict[str, Any], today: str) -> None:
        legacy_id = item["legacy_item_id"]
        entry = self.items.get(legacy_id) or {"first_seen": today}
        entry.update(
            {
                "first_seen": entry.get("first_seen") or today,
                "last_seen": today,
                "title": item.get("title"),
                "search_id": item.get("search_id"),
                "ebay_url": item.get("ebay_url"),
                "image_url": (item.get("image_urls") or [None])[0],
                "price_eur": item.get("price_eur"),
                "total_eur": item.get("total_eur"),
                "is_auction": item.get("is_auction"),
                "ends_at": item.get("ends_at"),
                "history": self.history_with(legacy_id, today, item.get("total_eur")),
            }
        )
        self.items[legacy_id] = entry

    def prune(self, today: date, keep_days: int = 120) -> int:
        removed = 0
        for key in list(self.items):
            last = parse_day(str(self.items[key].get("last_seen", "")))
            if last and (today - last).days > keep_days:
                del self.items[key]
                removed += 1
        return removed

    def save(self) -> None:
        write_json(self.path, {"version": 1, "items": dict(sorted(self.items.items()))})


# --------------------------------------------------------------------------- rejected/


def load_rejected_ids(rejected_dir: Path) -> dict[str, dict[str, Any]]:
    """legacy_item_id -> letzter Ablehnungseintrag (aus allen rejected/<datum>.json)."""
    out: dict[str, dict[str, Any]] = {}
    if not rejected_dir.is_dir():
        return out
    for path in sorted(rejected_dir.glob("*.json")):
        data = read_json(path, default={}) or {}
        for entry in data.get("items", []) if isinstance(data, dict) else []:
            lid = str(entry.get("legacy_item_id") or "")
            if lid:
                out[lid] = {**entry, "_date": path.stem}
    return out


def unchanged_rejected(legacy_id: str, current_price: float | None, rejected: dict[str, dict[str, Any]],
                       seen: SeenStore) -> bool:
    """True, wenn die KI den Artikel schon abgelehnt hat und der Preis gleich geblieben ist."""
    if legacy_id not in rejected or current_price is None:
        return False
    entry = seen.get(legacy_id) or {}
    last_price = entry.get("price_eur")
    return last_price is not None and abs(float(last_price) - current_price) < 0.005


# --------------------------------------------------------------------------- inbox schreiben


def _replace_with_retry(src: Path, dst: Path, attempts: int = 20) -> None:
    """os.replace; unter Windows halten Virenscanner/Indexer frische Dateien kurz fest -> kurz warten."""
    for i in range(attempts):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if i + 1 == attempts:
                raise
            time.sleep(0.25)


def write_day_atomic(inbox_dir: Path, day: str, build: Callable[[Path], None]) -> Path:
    """Baut den Tagesordner in einem Temp-Verzeichnis und ersetzt erst am Ende den echten.

    Bricht ``build`` ab, bleibt die inbox unverändert – es wird nie halb committet.
    """
    inbox_dir.mkdir(parents=True, exist_ok=True)
    tmp = inbox_dir / f".tmp-{day}-{os.getpid()}"
    final = inbox_dir / day
    if tmp.exists():
        shutil.rmtree(tmp)
    tmp.mkdir()
    try:
        build(tmp)
        if final.exists():
            shutil.rmtree(final)
        _replace_with_retry(tmp, final)
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    return final


# --------------------------------------------------------------------------- Aufräumen


@dataclass
class CleanupStats:
    inbox_dirs_removed: int = 0
    images_removed: int = 0
    bytes_freed: int = 0


def _date_of(path: Path, base: Path) -> date | None:
    for part in path.relative_to(base).parts:
        d = parse_day(Path(part).stem if part.endswith(".json") else part)
        if d:
            return d
    return None


def _remove_empty_dirs(base: Path) -> None:
    for dirpath, dirnames, filenames in os.walk(base, topdown=False):
        p = Path(dirpath)
        if p != base and not any(p.iterdir()):
            p.rmdir()


def cleanup(inbox_dir: Path, result_dirs: list[Path], today: date, *, inbox_days: int,
            image_days: int, dry_run: bool = False) -> CleanupStats:
    stats = CleanupStats()

    if inbox_dir.is_dir():
        for child in inbox_dir.iterdir():
            if not child.is_dir():
                continue
            if child.name.startswith(".tmp-"):
                if time.time() - child.stat().st_mtime > 3600:  # liegengebliebene Temp-Ordner
                    if not dry_run:
                        shutil.rmtree(child, ignore_errors=True)
                continue
            d = parse_day(child.name)
            if d and (today - d).days > inbox_days:
                log.info("Lösche unverarbeiteten inbox-Ordner %s", child.name)
                stats.inbox_dirs_removed += 1
                if not dry_run:
                    shutil.rmtree(child)

    for base in result_dirs:
        if not base.is_dir():
            continue
        for path in base.rglob("*"):
            if not path.is_file() or path.suffix.lower() not in IMAGE_EXTS:
                continue
            d = _date_of(path, base)
            if d is None:
                age_days = (time.time() - path.stat().st_mtime) / 86400
                too_old = age_days > image_days
            else:
                too_old = (today - d).days > image_days
            if too_old:
                stats.images_removed += 1
                stats.bytes_freed += path.stat().st_size
                if not dry_run:
                    path.unlink()
        if not dry_run:
            _remove_empty_dirs(base)
    return stats
