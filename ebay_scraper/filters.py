"""Vorfilter auf Suchtreffern (vor getItem) und Auswahl der Detail-Kandidaten.

Allgemein: Ausschlussregeln des Filterprofils, eigene Ausschlusswörter, "defekt"-Zustand,
unrealistisch billig im Vergleich zum Median. Profile mit ``capacity_check`` (Festplatten)
prüfen zusätzlich Kapazität, Mindestpreis je Kapazität und optional die Marke.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from statistics import median
from typing import Any

from .config import PrefilterSettings, Profile
from .search import is_auction, summary_price, summary_shipping, summary_total
from .tasks import SearchSpec

DEFECT_CONDITION_IDS = {"7000"}

# Kapazitätsangaben: "4TB", "4 TB", "4,0 TB", "4000GB", "4 Terabyte". GB erst ab 250 (sonst Cache o. Ä.)
_CAPACITY_RE = re.compile(
    r"(?<![\d.,])(\d{1,5}(?:[.,]\d{1,2})?)\s*(tb|tib|terabyte|gb|gib|gigabyte)(?![a-z])",
    re.IGNORECASE,
)


def detect_capacities(text: str) -> list[float]:
    """Alle unterschiedlichen Kapazitäten (in TB) in der Reihenfolge des Auftretens."""
    found: list[float] = []
    for num, unit in _CAPACITY_RE.findall(text or ""):
        value = float(num.replace(",", "."))
        if unit.lower().startswith("g"):
            if value < 250:
                continue
            value = value / 1000
        value = round(value, 1)
        if 0 < value <= 100 and value not in found:
            found.append(value)
    return found


def detect_capacity(text: str) -> float | None:
    caps = detect_capacities(text)
    return caps[0] if caps else None


def capacity_from_queries(spec: SearchSpec) -> float | None:
    """Gesuchte Kapazität aus den Suchbegriffen (für Profile mit capacity_check)."""
    for q in spec.queries:
        cap = detect_capacity(q)
        if cap:
            return cap
    return None


def min_price_for(capacity: float | None, table: dict[float, float]) -> float | None:
    """Mindestpreis für eine Kapazität; Zwischenwerte nutzen den nächstkleineren Eintrag."""
    if capacity is None or not table:
        return None
    if capacity in table:
        return table[capacity]
    lower = [k for k in table if k <= capacity]
    return table[max(lower)] if lower else None


def detect_brand(text: str, brands: dict[str, re.Pattern[str]]) -> str | None:
    for name, pattern in brands.items():
        if pattern.search(text or ""):
            return name
    return None


@dataclass
class PrefilterResult:
    kept: list[dict[str, Any]] = field(default_factory=list)
    rejected: list[dict[str, Any]] = field(default_factory=list)


def reject_entry(item: dict[str, Any], reason: str, detail: str = "") -> dict[str, Any]:
    return {
        "legacy_item_id": item.get("legacyItemId"),
        "item_id": item.get("itemId"),
        "search_id": item.get("_search_id"),
        "title": item.get("title"),
        "price_eur": summary_price(item),
        "shipping_eur": summary_shipping(item),
        "is_auction": is_auction(item),
        "ebay_url": item.get("itemWebUrl"),
        "reason": reason,
        "detail": detail,
    }


def check_item(item: dict[str, Any], spec: SearchSpec, profile: Profile) -> tuple[str, str] | None:
    """Regelprüfung eines Treffers. Gibt (Grund, Detail) zurück, wenn er rausfliegt, sonst None."""
    title = str(item.get("title") or "")
    text = f"{title} {item.get('condition') or ''}"

    if summary_price(item) is None:
        return "kein_preis", "Treffer ohne Preis"
    if str(item.get("conditionId") or "") in DEFECT_CONDITION_IDS:
        return "defekt", "Zustand „als Ersatzteil / defekt“"

    for rule in profile.exclude_rules:
        m = rule.pattern.search(text)
        if m and not (rule.unless and rule.unless.search(text)):
            return rule.reason, f"„{m.group(0).strip()}“"

    for word in spec.extra_excludes:
        if re.search(rf"(?<!\w){re.escape(word)}(?!\w)", text, re.IGNORECASE):
            return "eigenes_ausschlusswort", f"„{word}“"

    if profile.capacity_check:
        caps = detect_capacities(title)
        if len(caps) > 1:
            return "mehrere_kapazitaeten", ", ".join(f"{c:g} TB" for c in caps)
        wanted = capacity_from_queries(spec)
        if wanted and caps and abs(caps[0] - wanted) > 0.05:
            return "kapazitaet_passt_nicht", f"Titel {caps[0]:g} TB, gesucht {wanted:g} TB"
        if not is_auction(item):
            floor = min_price_for(caps[0] if caps else wanted, profile.min_price_per_capacity)
            total = summary_total(item)
            if floor is not None and total is not None and total < floor:
                return "zu_billig", f"{total:.2f} € < {floor:.2f} € Mindestpreis"

    if spec.require_known_brand and profile.brands and detect_brand(title, profile.brands) is None:
        return "unbekannte_marke", "keine Marke aus der Liste im Titel"

    return None


def prefilter(items: list[dict[str, Any]], spec: SearchSpec, settings: PrefilterSettings) -> PrefilterResult:
    profile = settings.profile(spec.profile)
    result = PrefilterResult()
    passed: list[dict[str, Any]] = []
    for item in items:
        verdict = check_item(item, spec, profile)
        if verdict:
            result.rejected.append(reject_entry(item, *verdict))
        else:
            item["_brand"] = detect_brand(str(item.get("title") or ""), profile.brands) if profile.brands else None
            passed.append(item)

    # Allgemeiner Fake-Check: Sofort-Kaufen weit unter dem Median der übrigen Treffer
    fixed_totals = [t for t in (summary_total(i) for i in passed if not is_auction(i)) if t is not None]
    threshold = None
    if len(fixed_totals) >= settings.cheap_min_results:
        threshold = median(fixed_totals) * settings.cheap_ratio
    for item in passed:
        total = summary_total(item)
        if threshold is not None and not is_auction(item) and total is not None and total < threshold:
            result.rejected.append(reject_entry(
                item, "verdaechtig_billig",
                f"{total:.2f} € < {settings.cheap_ratio:.0%} des Medians ({threshold / settings.cheap_ratio:.2f} €)"))
        else:
            result.kept.append(item)
    return result


def select_candidates(items: list[dict[str, Any]], n: int, *, auction_share: float = 0.25) -> list[dict[str, Any]]:
    """Die n günstigsten Treffer; höchstens ~25 % Auktionen (sonst verdrängen 1-€-Gebote alles).

    Nicht genutzte Auktionsplätze gehen an Sofort-Kaufen und umgekehrt.
    """
    def key(it: dict[str, Any]) -> float:
        total = summary_total(it)
        return total if total is not None else float("inf")

    fixed = sorted((i for i in items if not is_auction(i)), key=key)
    auctions = sorted((i for i in items if is_auction(i)), key=key)
    auction_slots = min(len(auctions), max(1, int(n * auction_share))) if auctions else 0
    fixed_slots = min(len(fixed), n - auction_slots)
    auction_slots = min(len(auctions), n - fixed_slots)
    chosen = fixed[:fixed_slots] + auctions[:auction_slots]
    return sorted(chosen, key=key)
