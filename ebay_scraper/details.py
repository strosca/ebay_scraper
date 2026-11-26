"""Aufbereitung der getItem-Antwort: Preise, Gutschein, Text, Regex-Hinweise, Bild-URLs."""

from __future__ import annotations

import re
from datetime import datetime, timezone
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urlparse

from .hints import extract_hints, hint_value

# --------------------------------------------------------------------------- Beträge


def _amount(obj: Any) -> float | None:
    try:
        return float(obj["value"])
    except (KeyError, TypeError, ValueError):
        return None


def item_is_auction(raw: dict[str, Any]) -> bool:
    opts = raw.get("buyingOptions") or []
    return "AUCTION" in opts and "FIXED_PRICE" not in opts


def item_price(raw: dict[str, Any]) -> float | None:
    if item_is_auction(raw):
        bid = _amount(raw.get("currentBidPrice"))
        if bid is not None:
            return bid
    return _amount(raw.get("price"))


def best_shipping(raw: dict[str, Any]) -> float | None:
    """Günstigste Versandoption (eBay rechnet sie dank X-EBAY-C-ENDUSERCTX für DE aus)."""
    costs = [c for c in (_amount(o.get("shippingCost")) for o in raw.get("shippingOptions") or []) if c is not None]
    return round(min(costs), 2) if costs else None


_PERCENT_RE = re.compile(r"(\d{1,2}(?:[.,]\d+)?)\s*%")


def best_coupon(raw: dict[str, Any], price: float | None) -> dict[str, Any] | None:
    """Bester verfügbarer Gutschein als ``{code, amount_eur, percent, expires_at, message}``."""
    best: dict[str, Any] | None = None
    for c in raw.get("availableCoupons") or []:
        amount = _amount(c.get("discountAmount"))
        percent: float | None = None
        m = _PERCENT_RE.search(str(c.get("message") or ""))
        if m:
            percent = float(m.group(1).replace(",", "."))
        if amount is None and percent is not None and price is not None:
            amount = round(price * percent / 100, 2)
        entry = {
            "code": c.get("redemptionCode"),
            "amount_eur": amount,
            "percent": percent,
            "expires_at": (c.get("constraint") or {}).get("expirationDate"),
            "message": c.get("message"),
            "terms_url": c.get("termsWebUrl"),
        }
        if best is None or (amount or 0) > (best.get("amount_eur") or 0):
            best = entry
    return best


def compute_total(price: float | None, shipping: float | None, coupon: dict[str, Any] | None) -> float | None:
    if price is None:
        return None
    discount = (coupon or {}).get("amount_eur") or 0.0
    return round(max(price + (shipping or 0.0) - discount, 0.0), 2)


# --------------------------------------------------------------------------- HTML -> Text


class _TextExtractor(HTMLParser):
    BLOCK = {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "table", "ul", "ol", "section"}
    SKIP = {"script", "style", "head", "title", "noscript"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag: str, attrs: Any) -> None:
        if tag in self.SKIP:
            self._skip += 1
        elif tag in self.BLOCK:
            self.parts.append("\n")
        elif tag in ("td", "th"):
            self.parts.append("\t")

    def handle_endtag(self, tag: str) -> None:
        if tag in self.SKIP:
            self._skip = max(0, self._skip - 1)
        elif tag in self.BLOCK and tag not in ("li", "tr", "br"):
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self._skip:
            # wie im Browser: Zeilenumbrüche im Quelltext sind nur Leerzeichen
            self.parts.append(re.sub(r"\s+", " ", data))


def html_to_text(html: str | None) -> str:
    if not html:
        return ""
    parser = _TextExtractor()
    parser.feed(html)
    parser.close()
    text = "".join(parser.parts).replace("\xa0", " ")
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in text.splitlines()]
    text = "\n".join(lines)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def aspects_dict(raw: dict[str, Any]) -> dict[str, str]:
    out: dict[str, str] = {}
    for a in raw.get("localizedAspects") or []:
        name, value = a.get("name"), a.get("value")
        if name and value is not None:
            out[str(name)] = str(value)
    return out


# --------------------------------------------------------------------------- Bilder


def is_ebay_image(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return host == "i.ebayimg.com" or host.endswith(".ebayimg.com")


def upgrade_image_url(url: str) -> str:
    """Größte Auflösung anfordern: .../s-l500.jpg -> .../s-l1600.jpg"""
    base = url.split("?", 1)[0]
    return re.sub(r"/s-l\d+\.(?:jpe?g|png|webp)$", "/s-l1600.jpg", base, flags=re.I)


def image_urls(raw: dict[str, Any], limit: int) -> list[tuple[str, str]]:
    """Liste von (große URL, Original-URL) – nur i.ebayimg.com, ohne Dubletten."""
    urls: list[str] = []
    main = (raw.get("image") or {}).get("imageUrl")
    if main:
        urls.append(main)
    urls += [img.get("imageUrl") for img in raw.get("additionalImages") or [] if img.get("imageUrl")]
    out: list[tuple[str, str]] = []
    seen: set[str] = set()
    for u in urls:
        if not is_ebay_image(u):
            continue
        big = upgrade_image_url(u)
        if big in seen:
            continue
        seen.add(big)
        out.append((big, u))
        if len(out) >= limit:
            break
    return out


# --------------------------------------------------------------------------- Gesamtobjekt


def build_item(
    raw: dict[str, Any],
    *,
    search_id: str,
    search_label: str,
    unit: str | None = None,
    wanted_capacity: float | None = None,
    force_kinds: list[str] | None = None,
    brand: str | None = None,
    first_seen: str,
    price_history: list[dict[str, Any]],
    now: datetime | None = None,
) -> tuple[dict[str, Any], str]:
    """Gibt (item.json-Inhalt ohne Bilderliste, Beschreibungstext) zurück.

    ``unit`` = "TB" (Profil Festplatten) berechnet zusätzlich einen Preis je Einheit.
    """
    now = now or datetime.now(timezone.utc)
    description = html_to_text(raw.get("description")) or html_to_text(raw.get("shortDescription"))
    aspects = aspects_dict(raw)
    title = str(raw.get("title") or "")
    category_path = str(raw.get("categoryPath") or "")

    price = item_price(raw)
    shipping = best_shipping(raw)
    coupon = best_coupon(raw, price)
    total = compute_total(price, shipping, coupon)
    seller = raw.get("seller") or {}
    returns = raw.get("returnTerms") or {}
    legacy_id = str(raw.get("legacyItemId") or "")
    hints = extract_hints(title, description, aspects, category_path=category_path,
                          extra_text=str(raw.get("conditionDescription") or ""), force_kinds=force_kinds)

    unit_price = None
    if unit == "TB":
        cap = hint_value(hints, "capacity_tb") or wanted_capacity
        if cap and total is not None:
            unit_price = {"value": round(total / cap, 2), "unit": "€/TB", "quantity": cap}

    item = {
        "legacy_item_id": legacy_id,
        "item_id": raw.get("itemId"),
        "search_id": search_id,
        "search_label": search_label,
        "title": title,
        "category_id": raw.get("categoryId"),
        "category_path": category_path,
        "brand": brand or aspects.get("Marke") or aspects.get("Brand"),
        "condition": raw.get("condition"),
        "condition_id": raw.get("conditionId"),
        "condition_description": raw.get("conditionDescription"),
        "price_eur": price,
        "shipping_eur": shipping,
        "coupon": coupon,
        "total_eur": total,
        "unit_price": unit_price,
        "is_auction": item_is_auction(raw),
        "bid_count": raw.get("bidCount"),
        "ends_at": raw.get("itemEndDate"),
        "seller": {
            "username": seller.get("username"),
            "feedback_score": seller.get("feedbackScore"),
            "feedback_percentage": seller.get("feedbackPercentage"),
            "account_type": seller.get("sellerAccountType"),
        },
        "seller_type": seller.get("sellerAccountType"),
        "returns_accepted": returns.get("returnsAccepted"),
        "return_period": returns.get("returnPeriod"),
        "item_location": raw.get("itemLocation"),
        "estimated_availabilities": raw.get("estimatedAvailabilities"),
        "first_seen": first_seen,
        "price_history": price_history,
        "ebay_url": raw.get("itemWebUrl") or (f"https://www.ebay.de/itm/{legacy_id}" if legacy_id else None),
        "extracted_hints": hints,
        "aspects": aspects,
        "fetched_at": now.astimezone(timezone.utc).isoformat(timespec="seconds"),
        "images": [],
        "image_urls": [],
        "raw": raw,
    }
    return item, description
