"""Der tägliche Lauf: suchen → vorfiltern → Details + Bilder → inbox/<datum>/ + state/."""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Protocol

from .api import BudgetExceeded, EbayApiError, NotFound
from .config import Config
from .details import build_item, image_urls
from .filters import capacity_from_queries, prefilter, reject_entry, select_candidates
from .images import ImageFetcher, download_images
from .jsonio import write_json
from .search import run_search, summary_price
from .storage import SeenStore, load_rejected_ids, unchanged_rejected, write_day_atomic
from .tasks import SearchSpec

log = logging.getLogger(__name__)


class Client(Protocol):
    calls_this_run: int

    def search(self, params: dict[str, Any]) -> dict[str, Any]: ...
    def get_item(self, item_id: str) -> dict[str, Any]: ...


@dataclass
class FetchResult:
    day_dir: Path
    candidates: int
    api_calls: int
    errors: list[str] = field(default_factory=list)


def _task_info(spec: SearchSpec, config: Config) -> dict[str, Any]:
    keys = ("id", "label", "queries", "category_ids", "category_names", "profile", "buying_options",
            "auction_ends_within_hours", "price_min_eur", "price_max_eur", "conditions", "ends_on", "notes")
    info = {k: getattr(spec, k) for k in keys}
    info["profile_label"] = config.prefilter.profile(spec.profile).label
    info["max_ranking"] = config.ranking.max_entries_per_task
    return info


def run_fetch(
    config: Config,
    client: Client,
    tasks: list[SearchSpec],
    *,
    day: date,
    fetch_image: ImageFetcher,
    now: datetime | None = None,
    dry_run: bool = False,
) -> FetchResult:
    started = time.monotonic()
    now = now or datetime.now(timezone.utc)
    today = day.isoformat()
    seen = SeenStore(config.state_dir / "seen.json")
    rejected = load_rejected_ids(config.rejected_dir)

    active = [t for t in tasks if t.is_active(day)]
    for t in tasks:
        if t.enabled and t.is_expired(day):
            log.info("Suchauftrag %s ist abgelaufen (Enddatum %s) – übersprungen", t.id, t.ends_on)
    if not active:
        raise EbayApiError("Keine aktiven Suchaufträge – bitte in der Weboberfläche einen aktivieren "
                           "oder das Enddatum verlängern.")

    prefilter_log: list[dict[str, Any]] = []
    task_infos: list[dict[str, Any]] = []
    errors: list[str] = []
    selected: list[tuple[SearchSpec, dict[str, Any]]] = []
    taken: set[str] = set()
    ok_searches = 0

    # ---- 1) Suchen + Vorfilter (je Auftrag)
    for spec in active:
        info = _task_info(spec, config)
        try:
            found = run_search(client, spec, country=config.country, now=now)
            ok_searches += 1
        except BudgetExceeded:
            raise
        except EbayApiError as exc:
            msg = f"Suche {spec.id} fehlgeschlagen: {exc}"
            log.error(msg)
            errors.append(msg)
            task_infos.append({**info, "error": str(exc)})
            continue

        result = prefilter(found, spec, config.prefilter)
        prefilter_log += result.rejected
        kept: list[dict[str, Any]] = []
        for item in result.kept:
            lid = str(item.get("legacyItemId") or "")
            if lid in taken:
                prefilter_log.append(_log_entry(item, "bereits_in_anderer_suche"))
            elif unchanged_rejected(lid, summary_price(item), rejected, seen):
                prefilter_log.append(_log_entry(item, "bereits_abgelehnt",
                                                f"am {rejected[lid].get('_date')}, Preis unverändert"))
            else:
                kept.append(item)
        chosen = select_candidates(kept, spec.detail_candidates)
        for item in chosen:
            taken.add(str(item.get("legacyItemId") or ""))
            selected.append((spec, item))
        for item in kept:
            if item not in chosen:
                prefilter_log.append(_log_entry(item, "nicht_unter_den_guenstigsten",
                                                f"nur {spec.detail_candidates} Detailabrufe"))
        task_infos.append({**info, "found": len(found), "prefiltered_out": len(result.rejected),
                           "candidates": len(chosen)})

    if ok_searches == 0:
        raise EbayApiError("Alle Suchen sind fehlgeschlagen: " + " | ".join(errors))

    # ---- 2) Details + Bilder, alles in einen Temp-Ordner
    candidates: list[dict[str, Any]] = []

    def build(tmp: Path) -> None:
        for spec, summary in selected:
            item_id = str(summary.get("itemId"))
            try:
                raw = client.get_item(item_id)
            except NotFound:
                log.info("Artikel %s nicht mehr verfügbar", item_id)
                prefilter_log.append(_log_entry(summary, "nicht_mehr_verfuegbar"))
                continue
            except BudgetExceeded:
                raise
            except EbayApiError as exc:
                msg = f"getItem {item_id} fehlgeschlagen: {exc}"
                log.warning(msg)
                errors.append(msg)
                continue

            lid = str(raw.get("legacyItemId") or summary.get("legacyItemId"))
            profile = config.prefilter.profile(spec.profile)
            item, description = build_item(
                raw,
                search_id=spec.id,
                search_label=spec.label,
                unit=profile.unit,
                wanted_capacity=capacity_from_queries(spec) if profile.capacity_check else None,
                force_kinds=["festplatte"] if profile.capacity_check else None,
                brand=summary.get("_brand"),
                first_seen=seen.first_seen(lid, today),
                price_history=[],
                now=now,
            )
            item["price_history"] = seen.history_with(lid, today, item["total_eur"])
            item_dir = tmp / lid
            item_dir.mkdir(parents=True, exist_ok=True)
            urls = image_urls(raw, config.output.images_per_item)
            item["image_urls"] = [orig for _, orig in urls]
            item["images"] = download_images(
                urls, item_dir, fetch_image,
                max_side=config.output.image_max_side_px, quality=config.output.image_jpeg_quality,
            )
            write_json(item_dir / "item.json", item)
            (item_dir / "description.txt").write_text(description + "\n", encoding="utf-8", newline="\n")
            candidates.append(item)

        candidates.sort(key=lambda it: (it["search_id"], it["total_eur"] is None, it["total_eur"] or 0))
        index = {
            "date": today,
            "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "duration_seconds": round(time.monotonic() - started, 1),
            "api_calls": client.calls_this_run,
            "dry_run": dry_run,
            "max_ranking_per_task": config.ranking.max_entries_per_task,
            "tasks": task_infos,
            "candidates": [_index_entry(it, today) for it in candidates],
            "errors": errors,
        }
        write_json(tmp / "index.json", index)
        write_json(tmp / "prefilter_log.json", {"date": today, "count": len(prefilter_log), "items": prefilter_log})

    day_dir = write_day_atomic(config.inbox_dir, today, build)

    # ---- 3) State erst nach erfolgreichem Schreiben aktualisieren
    for item in candidates:
        seen.record(item, today)
    seen.prune(day)
    seen.save()

    log.info("Fertig: %d Kandidaten, %d API-Calls, %d Fehler → %s",
             len(candidates), client.calls_this_run, len(errors), day_dir)
    return FetchResult(day_dir=day_dir, candidates=len(candidates), api_calls=client.calls_this_run, errors=errors)


def _log_entry(item: dict[str, Any], reason: str, detail: str = "") -> dict[str, Any]:
    return reject_entry(item, reason, detail)


def _index_entry(item: dict[str, Any], today: str) -> dict[str, Any]:
    return {
        "legacy_item_id": item["legacy_item_id"],
        "search_id": item["search_id"],
        "title": item["title"],
        "brand": item.get("brand"),
        "category_path": item.get("category_path"),
        "total_eur": item["total_eur"],
        "unit_price": item.get("unit_price"),
        "is_auction": item["is_auction"],
        "ends_at": item["ends_at"],
        "ebay_url": item["ebay_url"],
        "path": f"{item['legacy_item_id']}/",
        "image_count": len(item["images"]),
        "first_seen": item["first_seen"],
        "new_today": item["first_seen"] == today,
    }
