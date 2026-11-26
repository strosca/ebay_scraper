"""Suche über item_summary/search: Parameter bauen, Ergebnisse zusammenführen."""

from __future__ import annotations

import logging
from itertools import product
from datetime import datetime, timedelta, timezone
from typing import Any, Protocol

from .tasks import CONDITION_IDS, SearchSpec

log = logging.getLogger(__name__)


class SearchClient(Protocol):
    def search(self, params: dict[str, Any]) -> dict[str, Any]: ...


def _iso_z(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def build_params(spec: SearchSpec, query: str, mode: str, *, country: str, now: datetime,
                 category_id: str | None = None, zip_code: str | None = None) -> dict[str, Any]:
    """Parameter für einen Suchaufruf. ``mode`` ist FIXED_PRICE oder AUCTION.

    Die Browse API akzeptiert nur eine Kategorie pro Aufruf – mehrere Kategorien = mehrere Aufrufe.
    """
    filters = [
        f"buyingOptions:{{{mode}}}",
        f"itemLocationCountry:{country}",
        "priceCurrency:EUR",
    ]
    if spec.pickup_radius_km and zip_code:
        # Nur Abholung im Umkreis (eBay verlangt alle vier pickup-Filter zusammen)
        filters += [
            "deliveryOptions:{SELLER_ARRANGED_LOCAL_PICKUP}",
            f"pickupCountry:{country}",
            f"pickupPostalCode:{zip_code}",
            f"pickupRadius:{spec.pickup_radius_km}",
            "pickupRadiusUnit:km",
        ]
    else:
        filters.insert(2, f"deliveryCountry:{country}")
    if spec.price_min_eur is not None or spec.price_max_eur is not None:
        lo = f"{spec.price_min_eur:g}" if spec.price_min_eur is not None else ""
        hi = f"{spec.price_max_eur:g}" if spec.price_max_eur is not None else ""
        filters.append(f"price:[{lo}..{hi}]")
    if spec.conditions and set(spec.conditions) != set(CONDITION_IDS):
        ids = [str(i) for c in spec.conditions for i in CONDITION_IDS[c]]
        filters.append("conditionIds:{" + "|".join(ids) + "}")
    if mode == "AUCTION":
        filters.append(f"itemEndDate:[..{_iso_z(now + timedelta(hours=spec.auction_ends_within_hours))}]")
    params: dict[str, Any] = {
        "q": query,
        "sort": "price",
        "limit": spec.max_results,
        "filter": ",".join(filters),
    }
    if category_id:
        params["category_ids"] = category_id
    return params


def summary_price(item: dict[str, Any]) -> float | None:
    """Aktueller Preis eines Suchtreffers (bei Auktionen: aktuelles Gebot)."""
    src = item.get("currentBidPrice") if "AUCTION" in (item.get("buyingOptions") or []) else None
    src = src or item.get("price") or {}
    try:
        return float(src["value"])
    except (KeyError, TypeError, ValueError):
        return None


def summary_shipping(item: dict[str, Any]) -> float | None:
    costs: list[float] = []
    for opt in item.get("shippingOptions") or []:
        try:
            costs.append(float(opt["shippingCost"]["value"]))
        except (KeyError, TypeError, ValueError):
            continue
    return min(costs) if costs else None


def summary_total(item: dict[str, Any]) -> float | None:
    price = summary_price(item)
    if price is None:
        return None
    return round(price + (summary_shipping(item) or 0.0), 2)


def is_auction(item: dict[str, Any]) -> bool:
    opts = item.get("buyingOptions") or []
    return "AUCTION" in opts and "FIXED_PRICE" not in opts


def run_search(client: SearchClient, spec: SearchSpec, *, country: str, now: datetime | None = None,
               zip_code: str | None = None, stats: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """Alle Suchbegriffe × Angebotsformate abfragen, Dubletten entfernen, nach Gesamtpreis sortieren.

    Jeder Treffer bekommt ``_search_id`` und ``_mode``.
    """
    now = now or datetime.now(timezone.utc)
    if spec.pickup_radius_km and not zip_code:
        log.warning("Suche %s: Abholradius gesetzt, aber keine PLZ in config.yaml – suche ohne Umkreis", spec.id)
    seen: dict[str, dict[str, Any]] = {}
    total_hits = 0
    combos = product(spec.category_ids or [None], spec.buying_options, spec.queries)
    for category, mode, query in combos:
        params = build_params(spec, query, mode, country=country, now=now, category_id=category, zip_code=zip_code)
        result = client.search(params)
        total_hits += int(result.get("total") or 0)
        items = result.get("itemSummaries") or []
        log.info("Suche %s [%s, Kat. %s] „%s“: %d von %s Treffern", spec.id, mode, category or "alle",
                 query, len(items), result.get("total", "?"))
        for item in items:
            key = str(item.get("itemId") or item.get("legacyItemId"))
            if key in seen:
                continue
            item = dict(item)
            item["_search_id"] = spec.id
            item["_mode"] = mode
            seen[key] = item
    if stats is not None:
        stats["total_hits"] = total_hits
    merged = list(seen.values())
    merged.sort(key=lambda it: (summary_total(it) is None, summary_total(it) or 0.0))
    return merged
