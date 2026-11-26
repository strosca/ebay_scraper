"""inbox/<datum>/digest.md – kompakte Übersicht aller Kandidaten für die KI.

Statt pro Artikel item.json + description.txt einzeln zu öffnen, liest die KI zuerst diese eine Datei
(spart Zeit und Abo-Kontingent) und schaut danach gezielt Bilder und Details an.
"""

from __future__ import annotations

from typing import Any

DESC_LIMIT = 900


def _eur(v: Any) -> str:
    if v is None:
        return "?"
    return f"{float(v):,.2f} €".replace(",", "X").replace(".", ",").replace("X", ".")


def _price_line(item: dict[str, Any]) -> str:
    parts = [f"**{_eur(item.get('total_eur'))}** gesamt ({_eur(item.get('price_eur'))}"]
    ship = item.get("shipping_eur")
    parts.append(" + Versand ?" if ship is None else (" versandkostenfrei" if ship == 0 else f" + {_eur(ship)} Versand"))
    coupon = item.get("coupon")
    if coupon and coupon.get("amount_eur"):
        parts.append(f" − {_eur(coupon['amount_eur'])} Gutschein {coupon.get('code') or ''}".rstrip())
    parts.append(")")
    line = "".join(parts)
    up = item.get("unit_price")
    if up:
        line += f" · {_eur(up['value'])}/{str(up['unit']).removeprefix('€/')}"
    market = item.get("market") or {}
    if market.get("delta_pct") is not None:
        line += f" · {market['delta_pct']:+.0f} % ggü. Median ({_eur(market.get('median_eur'))})"
    return line


def _item_block(item: dict[str, Any], description: str) -> list[str]:
    lid = item["legacy_item_id"]
    lines = [f"### {lid} – {item.get('title', '')}", f"- Preis: {_price_line(item)}"]
    if item.get("is_auction"):
        lines.append(f"- Auktion: {item.get('bid_count') or 0} Gebote, endet {item.get('ends_at') or '?'} (UTC)")
    else:
        lines.append("- Sofort-Kaufen")
    cond = item.get("condition") or "?"
    if item.get("condition_description"):
        cond += f" – „{item['condition_description']}“"
    lines.append(f"- Zustand: {cond}")
    seller = item.get("seller") or {}
    seller_type = {"BUSINESS": "Händler", "INDIVIDUAL": "privat"}.get(str(item.get("seller_type")), "?")
    returns = {True: "ja", False: "nein"}.get(item.get("returns_accepted"), "?")
    period = item.get("return_period") or {}
    if item.get("returns_accepted") and period.get("value"):
        returns += f" ({period['value']} Tage)"
    loc = item.get("item_location") or {}
    lines.append(f"- Verkäufer: {seller.get('username') or '?'} ({seller.get('feedback_score', '?')} Bewertungen, "
                 f"{seller.get('feedback_percentage', '?')} %), {seller_type} · Rücknahme: {returns} · "
                 f"Standort: {loc.get('country', '?')} {loc.get('postalCode', '') or loc.get('city', '')}".rstrip())
    history = item.get("price_history") or []
    seen = f"- Erstmals gesehen: {item.get('first_seen')}"
    if len(history) >= 2:
        seen += " · Preisverlauf: " + " → ".join(_eur(h.get("total_eur")) for h in history[-5:])
    lines.append(seen)
    hints = (item.get("extracted_hints") or {}).get("fields") or []
    if hints:
        lines.append("- Vorauswertung (ungeprüft): " + "; ".join(
            f"{'⚠ ' if h.get('flag') else ''}{h.get('label')}: {h.get('display')}" for h in hints))
    for dup in item.get("photo_duplicates") or []:
        lines.append(f"- ⚠ Foto auch in Angebot {dup['legacy_item_id']} von {dup.get('seller') or '?'} "
                     f"({dup['date']}, {dup['image']})")
    aspects = item.get("aspects") or {}
    if aspects:
        lines.append("- Merkmale: " + "; ".join(f"{k}: {v}" for k, v in aspects.items()))
    images = item.get("images") or []
    lines.append(f"- Bilder: {', '.join(f'{lid}/{n}' for n in images) if images else 'keine'}")
    text = " ".join(description.split())
    if len(text) > DESC_LIMIT:
        text = text[:DESC_LIMIT].rsplit(" ", 1)[0] + " … (vollständig in description.txt)"
    lines.append(f"- Beschreibung: {text or '–'}")
    return lines


def build_digest(day: str, tasks: list[dict[str, Any]], items: list[tuple[dict[str, Any], str]],
                 max_ranking: int) -> str:
    out = [f"# Analyse-Übersicht {day}", "",
           "Je Artikel: `<id>/item.json` (alle Daten inkl. eBay-Rohdaten), `<id>/description.txt`, "
           "`<id>/img_XX.jpg`. Werte unter „Vorauswertung“ sind automatisch gelesen und **ungeprüft**.", ""]
    by_task: dict[str, list[tuple[dict[str, Any], str]]] = {}
    for item, desc in items:
        by_task.setdefault(item["search_id"], []).append((item, desc))
    for task in tasks:
        tid = task["id"]
        entries = by_task.get(tid, [])
        out.append(f"## Auftrag „{task['label']}“ (`{tid}`) – {len(entries)} Kandidaten")
        cats = ", ".join(n or f"ID {i}" for i, n in zip(task.get("category_ids") or [], task.get("category_names") or [])) \
            or "alle Kategorien"
        lo, hi = task.get("price_min_eur"), task.get("price_max_eur")
        price = f"{_eur(lo) if lo is not None else 'beliebig'} bis {_eur(hi) if hi is not None else 'beliebig'}"
        out.append(f"- Suchbegriffe: {', '.join(task.get('queries') or [])} · Kategorien: {cats} · "
                   f"Preis: {price} · Filterprofil: {task.get('profile_label') or task.get('profile')}")
        if task.get("pickup_radius_km"):
            out.append(f"- Nur Abholung im Umkreis von {task['pickup_radius_km']} km")
        out.append(f"- **Hinweise des Nutzers:** {task.get('notes') or '–'}")
        market = task.get("market")
        if market:
            line = (f"- Vergleich heute: Median {_eur(market['median_eur'])}, unteres Quartil {_eur(market['p25_eur'])}, "
                    f"günstigstes {_eur(market['min_eur'])} ({market['count']} Angebote nach Vorfilter)")
            if market.get("unit_median"):
                line += f" · Median {_eur(market['unit_median'])}/{str(market['unit']).removeprefix('€/')}"
            out.append(line)
        out.append(f"- Rangliste: höchstens {max_ranking} Einträge")
        out.append("")
        for item, desc in entries:
            out += _item_block(item, desc)
            out.append("")
    return "\n".join(out).rstrip() + "\n"
