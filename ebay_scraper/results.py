"""Liest gems/, rejected/ und inbox/ zu einheitlichen Angebots-Datensätzen (für Web + Log)."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .config import Config
from .jsonio import read_json
from .storage import IMAGE_EXTS, SeenStore, parse_day


@dataclass
class Offer:
    kind: str                      # gem | rejected | inbox
    day: str
    legacy_item_id: str
    search_id: str | None
    title: str
    ebay_url: str
    total_eur: float | None = None
    unit_price: dict[str, Any] | None = None   # {"value": 13.2, "unit": "€/TB"}
    price_eur: float | None = None
    shipping_eur: float | None = None
    coupon: dict[str, Any] | None = None
    is_auction: bool = False
    ends_at: str | None = None
    bid_count: int | None = None
    image: str | None = None       # lokaler Pfad (/img/...) oder eBay-URL
    rank: int | None = None
    verdict: str | None = None
    score: int | None = None
    headline: str | None = None
    reasoning: str | None = None
    attributes: list[dict[str, Any]] = field(default_factory=list)  # [{label, value, rating}]
    risks: list[str] = field(default_factory=list)
    reason: str | None = None
    category: str | None = None
    hints: list[dict[str, Any]] = field(default_factory=list)      # Vorauswertung (inbox)
    seller_type: str | None = None
    returns_accepted: bool | None = None
    first_seen: str | None = None
    price_history: list[dict[str, Any]] = field(default_factory=list)
    condition: str | None = None
    market_median: float | None = None   # Median des Auftrags am Tag (state/market.json)
    market_delta: float | None = None    # Abweichung in % (negativ = günstiger)
    photo_duplicates: int = 0

    @property
    def unit_value(self) -> float | None:
        try:
            return float((self.unit_price or {}).get("value"))
        except (TypeError, ValueError):
            return None


def _float(v: Any) -> float | None:
    try:
        return None if v is None else float(v)
    except (TypeError, ValueError):
        return None


def _unit_price(v: Any) -> dict[str, Any] | None:
    if isinstance(v, dict) and _float(v.get("value")) is not None and v.get("unit"):
        return {"value": float(v["value"]), "unit": str(v["unit"])}
    return None


def _attributes(v: Any) -> list[dict[str, Any]]:
    out = []
    for a in v if isinstance(v, list) else []:
        if isinstance(a, dict) and a.get("label") and a.get("value") not in (None, ""):
            rating = a.get("rating") if a.get("rating") in ("good", "ok", "bad", "neutral") else "neutral"
            out.append({"label": str(a["label"]), "value": str(a["value"]), "rating": rating,
                        "note": str(a.get("note") or "")})
    return out


def list_days(config: Config) -> list[str]:
    days: set[str] = set()
    for base in (config.gems_dir, config.rejected_dir):
        if base.is_dir():
            days |= {p.stem for p in base.glob("*.json") if parse_day(p.stem)}
    if config.inbox_dir.is_dir():
        days |= {p.name for p in config.inbox_dir.iterdir()
                 if p.is_dir() and parse_day(p.name) and (p / "index.json").exists()}
    return sorted(days, reverse=True)


def _first_image(folder: Path, area: str, rel: str) -> str | None:
    if not folder.is_dir():
        return None
    for p in sorted(folder.iterdir()):
        if p.suffix.lower() in IMAGE_EXTS:
            return f"/img/{area}/{rel}/{p.name}"
    return None


def _fallback_url(lid: str) -> str:
    return f"https://www.ebay.de/itm/{lid}"


def load_gems(config: Config, day: str, seen: SeenStore | None = None) -> list[Offer]:
    data = read_json(config.gems_dir / f"{day}.json", default={}) or {}
    seen = seen or SeenStore(config.state_dir / "seen.json")
    out: list[Offer] = []
    for g in data.get("items", []) if isinstance(data, dict) else []:
        lid = str(g.get("legacy_item_id") or "")
        if not lid:
            continue
        s = seen.get(lid) or {}
        out.append(Offer(
            kind="gem", day=day, legacy_item_id=lid, search_id=g.get("search_id") or s.get("search_id"),
            title=str(g.get("title") or s.get("title") or lid),
            ebay_url=g.get("ebay_url") or s.get("ebay_url") or _fallback_url(lid),
            total_eur=_float(g.get("total_eur")), unit_price=_unit_price(g.get("unit_price")),
            is_auction=bool(g.get("is_auction")), ends_at=g.get("ends_at"),
            image=_first_image(config.gems_dir / day / lid, "gems", f"{day}/{lid}") or s.get("image_url"),
            rank=g.get("rank"), verdict=g.get("verdict"), score=g.get("score"), headline=g.get("headline"),
            reasoning=g.get("reasoning"), attributes=_attributes(g.get("attributes")),
            risks=[str(r) for r in g.get("risks") or []], first_seen=s.get("first_seen"),
            price_history=list(s.get("history") or []),
        ))
    out.sort(key=lambda o: (str(o.search_id), o.rank is None, o.rank or 0))
    return out


def load_rejected(config: Config, day: str, seen: SeenStore | None = None) -> list[Offer]:
    data = read_json(config.rejected_dir / f"{day}.json", default={}) or {}
    seen = seen or SeenStore(config.state_dir / "seen.json")
    out: list[Offer] = []
    for r in data.get("items", []) if isinstance(data, dict) else []:
        lid = str(r.get("legacy_item_id") or "")
        if not lid:
            continue
        s = seen.get(lid) or {}
        out.append(Offer(
            kind="rejected", day=day, legacy_item_id=lid, search_id=r.get("search_id") or s.get("search_id"),
            title=str(r.get("title") or s.get("title") or lid),
            ebay_url=r.get("ebay_url") or s.get("ebay_url") or _fallback_url(lid),
            total_eur=_float(r.get("total_eur")) or _float(s.get("total_eur")),
            is_auction=bool(s.get("is_auction")), ends_at=s.get("ends_at"),
            image=_first_image(config.rejected_dir / day / lid, "rejected", f"{day}/{lid}") or s.get("image_url"),
            reason=r.get("reason"), category=r.get("category"), attributes=_attributes(r.get("attributes")),
            first_seen=s.get("first_seen"),
        ))
    return out


def load_inbox(config: Config, day: str) -> list[Offer]:
    base = config.inbox_dir / day
    index = read_json(base / "index.json", default={}) or {}
    out: list[Offer] = []
    for c in index.get("candidates", []) if isinstance(index, dict) else []:
        lid = str(c.get("legacy_item_id") or "")
        item = read_json(base / lid / "item.json", default={}) or {}
        hints = (item.get("extracted_hints") or {}).get("fields") or []
        out.append(Offer(
            kind="inbox", day=day, legacy_item_id=lid, search_id=c.get("search_id"),
            title=str(c.get("title") or lid), ebay_url=c.get("ebay_url") or _fallback_url(lid),
            total_eur=_float(c.get("total_eur")), unit_price=_unit_price(c.get("unit_price")),
            price_eur=_float(item.get("price_eur")), shipping_eur=_float(item.get("shipping_eur")),
            coupon=item.get("coupon"), is_auction=bool(c.get("is_auction")), ends_at=c.get("ends_at"),
            bid_count=item.get("bid_count"), image=_first_image(base / lid, "inbox", f"{day}/{lid}"),
            hints=[h for h in hints if isinstance(h, dict)], seller_type=item.get("seller_type"),
            returns_accepted=item.get("returns_accepted"), first_seen=c.get("first_seen"),
            price_history=list(item.get("price_history") or []), condition=item.get("condition"),
            photo_duplicates=len(item.get("photo_duplicates") or []),
        ))
    return out


def inbox_meta(config: Config, day: str) -> dict[str, Any]:
    index = read_json(config.inbox_dir / day / "index.json", default={}) or {}
    return {k: v for k, v in index.items() if k != "candidates"} if isinstance(index, dict) else {}


def latest_run(config: Config) -> dict[str, Any] | None:
    """Metadaten des letzten fetch-Laufs (aus .cache/last_run.json)."""
    return read_json(config.cache_dir / "last_run.json", default=None)


def format_summary(config: Config, day: str, *, limit: int = 5) -> str:
    """Kurze Textzusammenfassung für das Cron-Log (Top N je Suchauftrag)."""
    gems = load_gems(config, day)
    rejected = load_rejected(config, day)
    lines = [f"Ergebnisse {day}: {len(gems)} Empfehlungen, {len(rejected)} aussortiert"]
    current = None
    shown = 0
    for g in gems:
        if g.search_id != current:
            current, shown = g.search_id, 0
            lines.append(f" [{current}]")
        if shown >= limit:
            continue
        shown += 1
        price = f"{g.total_eur:.2f} €" if g.total_eur is not None else "? €"
        unit = f" ({g.unit_value:.2f} {g.unit_price['unit']})" if g.unit_value is not None and g.unit_price else ""
        lines.append(f"  #{g.rank or '-'} [{g.verdict or '?'}] {price}{unit}  {g.title[:70]}")
        lines.append(f"      {g.ebay_url}")
    return "\n".join(lines)
