"""Gemockte eBay-Daten für --dry-run, Tests und den Demo-Modus der Weboberfläche.

Drei Produktwelten (Festplatten, Waschmaschinen, Autos) – jeweils mit bewusstem Müll
(Ersatzteile, Attrappen, Fakes …), damit der Vorfilter etwas zu tun hat.
"""

from __future__ import annotations

import hashlib
import io
import re
import shutil
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from .jsonio import read_json, write_json

MOCK_CATEGORIES = [
    {"id": "56083", "name": "Interne Festplatten",
     "path": "Computer, Tablets & Netzwerk › Laufwerke & Speichermedien › Festplatten"},
    {"id": "131553", "name": "Externe Festplatten",
     "path": "Computer, Tablets & Netzwerk › Laufwerke & Speichermedien › Festplatten"},
    {"id": "71256", "name": "Waschmaschinen", "path": "Haushaltsgeräte › Waschen & Trocknen"},
    {"id": "9801", "name": "Autos", "path": "Auto & Motorrad: Fahrzeuge"},
    {"id": "175672", "name": "Notebooks & Netbooks", "path": "Computer, Tablets & Netzwerk › Laptops & Netbooks"},
    {"id": "9355", "name": "Handys & Smartphones", "path": "Handys & Kommunikation"},
]
_CAT_KEYWORDS = {
    "56083": ("festplatte", "hdd", "tb", "intern"), "131553": ("festplatte", "extern", "tb", "usb"),
    "71256": ("wasch", "waschmaschine", "trockner"), "9801": ("auto", "golf", "pkw", "fahrzeug", "kombi"),
    "175672": ("notebook", "laptop", "thinkpad"), "9355": ("handy", "smartphone", "iphone"),
}


def _kind(q: str, category: str) -> str:
    ql = q.lower()
    if category in ("71256",) or "wasch" in ql:
        return "washer"
    if category in ("9801",) or re.search(r"\b(golf|auto|pkw|kombi)\b", ql):
        return "car"
    return "hdd"


def _cap_from(q: str) -> int:
    m = re.search(r"(\d+)\s*tb", q, re.I)
    return int(m.group(1)) if m else 4


# --------------------------------------------------------------------------- Vorlagen


def _hdd_templates(cap: int, external: bool) -> list[dict[str, Any]]:
    c = cap
    if external:
        good = [
            dict(t=f"WD Elements Desktop {c}TB externe Festplatte USB 3.0 inkl. USB-Kabel WDBWLG0{c:02d}0HBK", f=0.92,
                 ship=0.0, cond="Gebraucht", hours=8123, realloc=0, pending=0, smr=False, biz=False),
            dict(t=f"Seagate Expansion Desktop {c}TB STKP{c}000400 USB 3.0", f=1.0, ship=4.99, cond="Neu",
                 coupon={"amount": 5}, smr=False, biz=True),
            dict(t=f"Toshiba Canvio Basics {c}TB extern 2,5 Zoll USB 3.2", f=1.05, ship=3.9, cond="Gebraucht",
                 hours=15230, realloc=8, pending=0, smr=True, biz=False),
            dict(t=f"WD My Book {c}TB externe Festplatte USB 3.0 – gebraucht, top", f=0.8, ship=5.49, cond="Gebraucht",
                 auction=True, ends_h=5, hours=2210, realloc=0, pending=0, biz=False),
            dict(t=f"Intenso Memory Center {c}TB 3,5 Zoll extern OVP", f=1.1, ship=0.0, cond="Neu",
                 coupon={"percent": 10}, biz=True),
        ]
    else:
        good = [
            dict(t=f"Seagate IronWolf {c}TB NAS ST{c}000VN008 3.5\" SATA CMR", f=0.95, ship=4.99, cond="Gebraucht",
                 hours=12345, realloc=0, pending=0, uncorr=0, cycles=87, coupon={"amount": 5}, smr=False, biz=True),
            dict(t=f"WD Red Plus {c}TB WD{c}0EFZX 3,5 Zoll SATA 5400rpm", f=1.0, ship=0.0, cond="Gebraucht",
                 hours=23456, realloc=0, pending=0, cycles=412, smr=False, biz=False),
            dict(t=f"Toshiba MG04ACA{c}00E {c}TB Enterprise HDD 7200rpm", f=1.02, ship=5.99, cond="Generalüberholt",
                 bad0=True, coupon={"percent": 10}, biz=True),
            dict(t=f"HGST Ultrastar 7K6000 {c}TB HUS7260{c}0ALE610 SATA", f=0.55, ship=6.49, cond="Gebraucht",
                 auction=True, ends_h=4, hours=41022, realloc=0, pending=2, biz=False),
            dict(t=f"Seagate Barracuda {c}TB ST{c}000DM004 SATA 3,5\"", f=0.9, ship=4.5, cond="Gebraucht",
                 hours=9876, realloc=0, pending=0, smr=True, biz=False, img_of=0),
            dict(t=f"WD Purple {c}TB WD{c}0PURZ Überwachung", f=0.7, ship=5.0, cond="Gebraucht",
                 auction=True, ends_h=20, hours=30500, realloc=0, pending=0, biz=False),
        ]
    junk = [
        dict(t=f"Festplatten Caddy für {c}TB 3,5 Zoll HDD", f=0.4, ship=2.0, cond="Neu"),
        dict(t=f"Samsung 870 QVO SSD {c}TB SATA", f=2.5, ship=0.0, cond="Neu"),
        dict(t=f"2x {c}TB Seagate Barracuda Bundle", f=1.8, ship=6.99, cond="Gebraucht"),
        dict(t=f"1TB 2TB {c}TB 8TB Externe Festplatte USB 3.0 Mobile", f=0.35, ship=0.0, cond="Neu"),
        dict(t=f"NoName {c}TB HDD SATA neu OVP", f=0.4, ship=0.0, cond="Neu"),
        dict(t=f"Xytronic {c}TB Festplatte Desktop", f=0.95, ship=4.0, cond="Gebraucht"),
        dict(t=f"WD Blue {c}TB defekt für Bastler", f=0.5, ship=4.0, cond="Gebraucht"),
        dict(t=f"Seagate Exos X12 {c * 3}TB ST{c * 3}000NM0007", f=1.3, ship=0.0, cond="Gebraucht"),
        dict(t=f"Seagate SAS {c}TB ST{c}000NM0025 12G", f=0.6, ship=5.0, cond="Gebraucht"),
    ]
    base = {4: 58.0, 8: 115.0, 12: 165.0}.get(cap, cap * 14.0)
    for t in good + junk:
        t["price"] = round(base * t["f"], 2)
        t["aspects"] = {"Marke": t["t"].split()[0], "Speicherkapazität": f"{cap} TB",
                        "Schnittstelle": "USB 3.0" if external else "SATA III"}
    return good + junk


def _washer_templates() -> list[dict[str, Any]]:
    items = [
        dict(t="Bosch Serie 6 WAU28T40 Waschmaschine 9 kg 1400 U/min A", price=329.0, ship=0.0, cond="Gebraucht",
             biz=False, pickup=True, desc="Baujahr 2021, läuft einwandfrei, mit Rechnung. Nur Abholung.",
             aspects={"Marke": "Bosch", "Modell": "WAU28T40", "Energieeffizienzklasse": "A",
                      "Fassungsvermögen": "9 kg", "Schleuderdrehzahl": "1400 U/min", "Baujahr": "2021"}),
        dict(t="Miele W1 WCD330 Waschmaschine 8 kg weiß", price=549.0, ship=39.0, cond="Gebraucht", biz=True,
             desc="Generalüberholt vom Fachhändler, 12 Monate Garantie.",
             aspects={"Marke": "Miele", "Modell": "WCD330", "Energieeffizienzklasse": "A",
                      "Fassungsvermögen": "8 kg", "Schleuderdrehzahl": "1400 U/min", "Baujahr": "2019"}),
        dict(t="Samsung WW80T534AAW Waschmaschine 8kg EcoBubble", price=279.0, ship=0.0, cond="Gebraucht",
             biz=False, desc="Zwei Jahre alt, kleine Delle an der Seite.",
             aspects={"Marke": "Samsung", "Energieeffizienzklasse": "B", "Fassungsvermögen": "8 kg",
                      "Schleuderdrehzahl": "1400 U/min", "Baujahr": "2022"}),
        dict(t="AEG Lavamat 7 kg Waschmaschine L6FB54470", price=120.0, ship=0.0, cond="Gebraucht", biz=False,
             auction=True, ends_h=6, desc="Funktioniert, Energieeffizienzklasse A+++ (alte Skala), Baujahr 2016.",
             aspects={"Marke": "AEG", "Fassungsvermögen": "7 kg", "Schleuderdrehzahl": "1400 U/min"}),
        dict(t="Siemens iQ500 WM14N0A1 Waschmaschine 8kg Neu OVP", price=489.0, ship=0.0, cond="Neu", biz=True,
             coupon={"amount": 20}, desc="Neu und originalverpackt. Energieeffizienzklasse C.",
             aspects={"Marke": "Siemens", "Modell": "WM14N0A1", "Energieeffizienzklasse": "C",
                      "Fassungsvermögen": "8 kg", "Schleuderdrehzahl": "1400 U/min"}),
        dict(t="Waschmaschine Bosch Ersatzteil Trommel Lager", price=45.0, ship=9.9, cond="Gebraucht"),
        dict(t="Waschmaschine defekt Fehler E18 Bastler", price=30.0, ship=0.0, cond="Gebraucht"),
        dict(t="Neue Waschmaschine 10kg nur 49 Euro Sonderposten", price=49.0, ship=0.0, cond="Neu"),
        dict(t="Suche Waschmaschine günstig", price=25.0, ship=0.0, cond="Gebraucht"),
        dict(t="Beko WML 61633 Waschmaschine 6 kg", price=150.0, ship=0.0, cond="Gebraucht",
             aspects={"Marke": "Beko", "Energieeffizienzklasse": "D", "Fassungsvermögen": "6 kg"}),
        dict(t="Gorenje WNEI84APS Waschmaschine 8 kg", price=260.0, ship=29.0, cond="Gebraucht",
             aspects={"Marke": "Gorenje", "Energieeffizienzklasse": "A"}),
        dict(t="LG F4WV708P1E Waschmaschine 8kg AI DD", price=310.0, ship=0.0, cond="Gebraucht",
             aspects={"Marke": "LG", "Energieeffizienzklasse": "A"}),
    ]
    return items


def _car_templates() -> list[dict[str, Any]]:
    return [
        dict(t="VW Golf 7 1.4 TSI Comfortline, 1. Hand, Scheckheft", price=11900.0, ship=0.0, cond="Gebraucht",
             biz=False, desc="Unfallfrei, HU bis 05/2026, Zahnriemen neu.",
             aspects={"Marke": "Volkswagen", "Modell": "Golf", "Kilometerstand": "98.500 km", "Erstzulassung": "03/2016",
                      "Leistung": "125 PS", "Kraftstoff": "Benzin", "Getriebe": "Schaltgetriebe",
                      "Anzahl der Fahrzeughalter": "1"}),
        dict(t="VW Golf 7 Variant 2.0 TDI Highline DSG", price=13450.0, ship=0.0, cond="Gebraucht", biz=True,
             desc="Händlerfahrzeug, 12 Monate Gewährleistung, HU neu.",
             aspects={"Marke": "Volkswagen", "Modell": "Golf", "Kilometerstand": "142.000 km",
                      "Erstzulassung": "07/2017", "Leistung": "150 PS", "Kraftstoff": "Diesel", "Getriebe": "Automatik"}),
        dict(t="VW Golf 7 GTI Performance", price=17800.0, ship=0.0, cond="Gebraucht", biz=False,
             desc="Leichter Hagelschaden, sonst top. TÜV bis 11/2025.",
             aspects={"Marke": "Volkswagen", "Kilometerstand": "76.000 km", "Erstzulassung": "2017",
                      "Leistung": "245 PS", "Kraftstoff": "Benzin"}),
        dict(t="VW Golf 7 1.6 TDI Trendline", price=7900.0, ship=0.0, cond="Gebraucht", biz=False,
             auction=True, ends_h=9, desc="EZ 2014, 198.000 km, HU 02/2026.",
             aspects={"Marke": "Volkswagen", "Kraftstoff": "Diesel"}),
        dict(t="VW Golf 7 Motor Ersatzteile Schlachtfest", price=500.0, ship=0.0, cond="Gebraucht"),
        dict(t="VW Golf 7 Spielzeugauto Modell 1:18", price=25.0, ship=4.9, cond="Neu"),
        dict(t="VW Golf 7 1.2 TSI nur 2000 Euro!!", price=2000.0, ship=0.0, cond="Gebraucht"),
        dict(t="VW Golf 7 1.0 TSI Join", price=12500.0, ship=0.0, cond="Gebraucht", biz=True,
             aspects={"Marke": "Volkswagen", "Kilometerstand": "64.000 km", "Erstzulassung": "2019"}),
        dict(t="VW Golf 7 1.5 TSI IQ.Drive", price=15900.0, ship=0.0, cond="Gebraucht", biz=True,
             aspects={"Marke": "Volkswagen", "Kilometerstand": "55.000 km", "Erstzulassung": "2019"}),
        dict(t="VW Golf 7 Comfortline Navi", price=10900.0, ship=0.0, cond="Gebraucht", biz=False,
             aspects={"Marke": "Volkswagen", "Kilometerstand": "120.000 km"}),
    ]


def _description(t: dict[str, Any]) -> str:
    lines = [f"<p><b>{t['t']}</b></p>"]
    if t.get("desc"):
        lines.append(f"<p>{t['desc']}</p>")
    if t.get("hours") is not None:
        lines.append("<p>Verkauft wird die abgebildete Festplatte aus meinem NAS.</p>")
        lines.append("<p>SMART-Werte (CrystalDiskInfo, siehe Screenshot):<br>")
        lines.append(f"Betriebsstunden: {t['hours']:,}".replace(",", ".") + " h<br>")
        if t.get("cycles") is not None:
            lines.append(f"Einschaltvorgänge: {t['cycles']}<br>")
        if t.get("realloc") is not None:
            lines.append(f"Reallocated Sectors Count: {t['realloc']}<br>")
        if t.get("pending") is not None:
            lines.append(f"Current Pending Sector: {t['pending']}<br>")
        if t.get("uncorr") is not None:
            lines.append(f"Offline Uncorrectable: {t['uncorr']}")
        lines.append("</p>")
    if t.get("bad0"):
        lines.append("<p>Generalüberholt, vollständig getestet, 0 defekte Sektoren.</p>")
    if t.get("smr") is True:
        lines.append("<p>Aufzeichnung: SMR.</p>")
    elif t.get("smr") is False:
        lines.append("<p>CMR-Platte, ideal für NAS / RAID.</p>")
    lines.append("<ul><li>Gut verpackt bzw. Abholung möglich</li><li>Privatverkauf, keine Rücknahme</li></ul>")
    return "\n".join(lines)


class MockEbayClient:
    """Verhält sich wie EbayClient.search/get_item/category_suggestions, ganz ohne Netzwerk."""

    def __init__(self, now: datetime | None = None):
        self.now = now or datetime.now(timezone.utc)
        self.calls_this_run = 0
        self._items: dict[str, dict[str, Any]] = {}

    def _make(self, kind: str, key: int, idx: int, t: dict[str, Any], category: str) -> dict[str, Any]:
        lid = str(110_000_000_000 + key * 1000 + idx)
        price = float(t["price"])
        auction = bool(t.get("auction"))
        # "img_of": Foto eines anderen Angebots (anderer Verkäufer) wiederverwenden -> Fake-Indiz für die Foto-Prüfung
        img_lid = str(110_000_000_000 + key * 1000 + t["img_of"]) if "img_of" in t else lid
        img_base = f"https://i.ebayimg.com/images/g/mock-{img_lid}"
        cat = next((c for c in MOCK_CATEGORIES if c["id"] == category), None)
        summary: dict[str, Any] = {
            "itemId": f"v1|{lid}|0",
            "legacyItemId": lid,
            "title": t["t"],
            "price": {"value": f"{price:.2f}", "currency": "EUR"},
            "buyingOptions": ["AUCTION"] if auction else ["FIXED_PRICE"],
            "condition": t.get("cond", "Gebraucht"),
            "conditionId": "1000" if t.get("cond") == "Neu" else "3000",
            "shippingOptions": [{"shippingCostType": "FIXED",
                                 "shippingCost": {"value": f"{t.get('ship', 0):.2f}", "currency": "EUR"}}],
            "image": {"imageUrl": f"{img_base}/s-l225.jpg"},
            "itemWebUrl": f"https://www.ebay.de/itm/{lid}",
            "itemLocation": {"country": "DE", "postalCode": "1****"},
            "seller": {"username": f"verkaeufer_{idx}", "feedbackPercentage": "99.5", "feedbackScore": 120 + idx * 37},
            "categories": [{"categoryId": category}] if category else [],
        }
        if auction:
            summary["currentBidPrice"] = {"value": f"{price:.2f}", "currency": "EUR"}
            summary["bidCount"] = 3 + idx % 5
            summary["itemEndDate"] = (self.now + timedelta(hours=t.get("ends_h", 10))).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        detail = dict(summary)
        coupons = []
        if t.get("coupon"):
            cp = t["coupon"]
            coupon: dict[str, Any] = {"redemptionCode": "WINTER5" if "amount" in cp else "PROZENT10",
                                      "constraint": {"expirationDate": (self.now + timedelta(days=3)).strftime("%Y-%m-%dT%H:%M:%S.000Z")}}
            if "amount" in cp:
                coupon["discountAmount"] = {"value": f"{cp['amount']:.2f}", "currency": "EUR"}
                coupon["message"] = f"Spare {cp['amount']} € mit Code WINTER5"
            else:
                coupon["message"] = f"{cp['percent']} % Rabatt mit Code PROZENT10"
            coupons.append(coupon)
        # SMART-Screenshot mit den Werten dieses Artikels (in der URL kodiert, damit der Bildgenerator sie kennt)
        smart_vals = "-".join(str(t.get(k) or 0) for k in ("hours", "realloc", "pending", "cycles"))
        extra_imgs = ([{"imageUrl": f"https://i.ebayimg.com/images/g/mock-{lid}-smart-{smart_vals}/s-l500.jpg"}]
                      if t.get("hours") is not None else [])
        extra_imgs.append({"imageUrl": f"{img_base}-b/s-l500.jpg"})
        detail.update({
            "description": _description(t),
            "additionalImages": extra_imgs,
            "returnTerms": {"returnsAccepted": bool(t.get("biz")),
                            **({"returnPeriod": {"value": 30, "unit": "CALENDAR_DAY"}} if t.get("biz") else {})},
            "seller": {**summary["seller"], "sellerAccountType": "BUSINESS" if t.get("biz") else "INDIVIDUAL"},
            "conditionDescription": "Voll funktionsfähig." if t.get("cond") != "Neu" else None,
            "localizedAspects": [{"type": "STRING", "name": k, "value": v} for k, v in (t.get("aspects") or {}).items()],
            "availableCoupons": coupons,
            "categoryId": category or None,
            "categoryPath": (cat["path"].replace(" › ", "|") + "|" + cat["name"]) if cat else "",
            "estimatedAvailabilities": [{"estimatedAvailabilityStatus": "IN_STOCK", "estimatedAvailableQuantity": 1}],
        })
        self._items[summary["itemId"]] = detail
        return summary

    def search(self, params: dict[str, Any]) -> dict[str, Any]:
        self.calls_this_run += 1
        q = str(params.get("q", ""))
        category = str(params.get("category_ids", ""))
        kind = _kind(q, category)
        if kind == "hdd":
            cap = _cap_from(q)
            external = category == "131553"
            templates, key = _hdd_templates(cap, external), cap * 10 + (5 if external else 0)
            category = category or ("131553" if external else "56083")
        elif kind == "washer":
            templates, key, category = _washer_templates(), 900, category or "71256"
        else:
            templates, key, category = _car_templates(), 950, category or "9801"
        flt = str(params.get("filter", ""))
        want_auction = "buyingOptions:{AUCTION}" in flt
        m = re.search(r"price:\[([\d.]*)\.\.([\d.]*)\]", flt)
        lo = float(m.group(1)) if m and m.group(1) else None
        hi = float(m.group(2)) if m and m.group(2) else None
        out = []
        for idx, t in enumerate(templates):
            s = self._make(kind, key, idx, t, category)
            if bool(t.get("auction")) != want_auction:
                continue
            p = float(s["price"]["value"])
            if (lo is not None and p < lo) or (hi is not None and p > hi):
                continue
            out.append(s)
        out.sort(key=lambda s: float(s["price"]["value"]) + float(s["shippingOptions"][0]["shippingCost"]["value"]))
        limit = int(params.get("limit", 50))
        return {"total": len(out), "limit": limit, "itemSummaries": out[:limit]}

    def get_item(self, item_id: str) -> dict[str, Any]:
        self.calls_this_run += 1
        if item_id not in self._items:
            from .api import NotFound

            raise NotFound(f"Mock: {item_id} unbekannt", status=404)
        return self._items[item_id]

    def category_suggestions(self, query: str) -> list[dict[str, str]]:
        self.calls_this_run += 1
        words = [w for w in re.split(r"\W+", query.lower()) if len(w) > 1]
        scored = []
        for c in MOCK_CATEGORIES:
            hay = f"{c['name']} {c['path']}".lower()
            score = sum(1 for w in words if w in hay or any(w.startswith(k) or k in w for k in _CAT_KEYWORDS[c["id"]]))
            if score:
                scored.append((score, c))
        return [c for _, c in sorted(scored, key=lambda x: -x[0])]


# --------------------------------------------------------------------------- Bilder


def mock_image_fetcher(url: str) -> bytes:
    """Erzeugt ein Platzhalterbild: Produktfoto oder SMART-Screenshot (je nach URL)."""
    from PIL import Image, ImageDraw, ImageFont

    lid = re.search(r"mock-(\d+)", url)
    seed = int(hashlib.sha1(url.encode()).hexdigest()[:6], 16)
    smart_m = re.search(r"-smart-(\d+)-(\d+)-(\d+)-(\d+)/", unquote(url))
    smart = smart_m is not None
    try:
        font = ImageFont.load_default(size=36)
        small = ImageFont.load_default(size=26)
    except TypeError:  # sehr altes Pillow
        font = small = ImageFont.load_default()
    if smart:
        img = Image.new("RGB", (1600, 1000), (245, 245, 245))
        d = ImageDraw.Draw(img)
        d.rectangle((0, 0, 1600, 70), fill=(60, 110, 180))
        d.text((24, 16), "CrystalDiskInfo (Demo)", fill="white", font=font)
        d.rectangle((40, 110, 400, 220), fill=(80, 170, 90))
        d.text((70, 140), "Status: Gut", fill="white", font=font)
        hours, realloc, pending, cycles = smart_m.groups()  # type: ignore[union-attr]
        rows = [("05", "Reallocated Sectors Count", realloc), ("09", "Power-On Hours", hours),
                ("0C", "Power Cycle Count", cycles), ("C5", "Current Pending Sector", pending),
                ("C6", "Uncorrectable Sector Count", "0")]
        for i, (aid, name, raw) in enumerate(rows):
            y = 280 + i * 70
            d.text((60, y), aid, fill=(30, 30, 30), font=small)
            d.text((160, y), name, fill=(30, 30, 30), font=small)
            d.text((1300, y), raw, fill=(30, 30, 30), font=small)
    else:
        import random

        rnd = random.Random(seed)
        hue = (seed % 120 + 40, (seed >> 4) % 120 + 60, (seed >> 8) % 120 + 90)
        img = Image.new("RGB", (1600, 1200), hue)
        d = ImageDraw.Draw(img)
        # „Fotohintergrund“: viele zufällige Flächen, damit es kein flaches Bild ist
        for _ in range(260):
            x, y = rnd.randrange(0, 1600), rnd.randrange(0, 1200)
            w, hh = rnd.randrange(30, 260), rnd.randrange(30, 220)
            shade = tuple(max(0, min(255, c + rnd.randrange(-90, 90))) for c in hue)
            (d.ellipse if rnd.random() < 0.5 else d.rectangle)((x, y, x + w, y + hh), fill=shade)
        d.rounded_rectangle((300, 250, 1300, 950), radius=40, fill=(225, 225, 230))
        d.rectangle((420, 380, 1180, 700), fill=(255, 255, 255))
        d.text((460, 420), "Produktfoto (Demo)", fill=(20, 20, 20), font=font)
        d.text((460, 500), f"Artikel {lid.group(1) if lid else '?'}", fill=(60, 60, 60), font=small)
        # Fotos klein als JPEG (schnell); Screenshots bleiben PNG, damit die Umwandlung getestet wird
        buf = io.BytesIO()
        img.resize((800, 600), Image.Resampling.BILINEAR).save(buf, "JPEG", quality=88)
        return buf.getvalue()
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()


# --------------------------------------------------------------------------- Demo-KI


def _field(item: dict[str, Any], key: str) -> Any:
    for f in (item.get("extracted_hints") or {}).get("fields", []):
        if f.get("key") == key:
            return f.get("value")
    return None


def _attributes(item: dict[str, Any]) -> tuple[list[dict[str, Any]], str | None]:
    """Demo-Bewertung: wählt je Produktart passende Eigenschaften und bewertet sie.

    Gibt (attributes, Ablehnungsgrund oder None) zurück.
    """
    kinds = (item.get("extracted_hints") or {}).get("kinds", [])
    attrs: list[dict[str, Any]] = []
    reject: str | None = None

    def add(label: str, value: str, rating: str = "neutral") -> None:
        attrs.append({"label": label, "value": value, "rating": rating})

    if "festplatte" in kinds:
        hours = _field(item, "power_on_hours")
        pending = _field(item, "pending_sectors") or 0
        realloc = _field(item, "reallocated_sectors") or 0
        if pending or _field(item, "uncorrectable_sectors"):
            reject = f"{pending} Pending Sectors laut Beschreibung"
        elif realloc:
            reject = f"{realloc} reallozierte Sektoren"
        if hours is not None:
            add("SMART", "gut" if hours < 20000 and not realloc else "ok", "good" if hours < 20000 else "ok")
            add("Betriebsstunden", f"{hours:,} h".replace(",", "."), "good" if hours < 20000 else "ok" if hours < 40000 else "bad")
        else:
            add("SMART", "keine Angabe", "ok")
        rec = _field(item, "recording")
        if rec:
            add("Aufzeichnung", rec, "good" if rec == "CMR" else "bad")
            if rec == "SMR" and item["search_id"].startswith("intern"):
                reject = reject or "SMR – für NAS ungeeignet"
        model = _field(item, "model_number")
        if model:
            add("Modell", model)
    elif "fahrzeug" in kinds:
        km = _field(item, "mileage_km")
        if isinstance(km, int):
            add("Kilometerstand", f"{km:,} km".replace(",", "."), "good" if km < 100000 else "ok" if km < 160000 else "bad")
        ez = _field(item, "first_registration")
        if ez:
            add("Erstzulassung", str(ez))
        hu = _field(item, "inspection_until")
        if hu:
            add("HU bis", str(hu), "good")
        power = _field(item, "power")
        if power:
            add("Leistung", str(power))
        if _field(item, "accident_damage"):
            add("Schaden", "Hagelschaden erwähnt", "bad")
        elif _field(item, "accident_free"):
            add("Unfallfrei", "ja", "good")
    elif "haushaltsgeraet" in kinds:
        eek = _field(item, "energy_class")
        if eek:
            add("Effizienz", str(eek), "good" if str(eek).startswith(("A", "B")) else "ok" if str(eek) == "C" else "bad")
        cap = _field(item, "capacity")
        if cap:
            add("Fassungsvermögen", str(cap))
        rpm = _field(item, "spin_rpm")
        if rpm:
            add("Schleudern", str(rpm))
        year = _field(item, "year")
        if year:
            add("Baujahr", str(year), "good" if str(year) >= "2019" else "ok")
    if _field(item, "warranty"):
        add("Garantie", str(_field(item, "warranty")), "good")
    if _field(item, "invoice"):
        add("Rechnung", "vorhanden", "good")
    return attrs, reject


def simulate_ai(root: Path, day: str, max_per_task: int | None = None) -> None:
    """Spielt die Cloud-KI nach: inbox/<day> → gems/ + rejected/, inbox/<day> löschen."""
    inbox = root / "inbox" / day
    index = read_json(inbox / "index.json", default=None)
    if not index:
        return
    if max_per_task is None:
        max_per_task = int(index.get("max_ranking_per_task") or 25)
    by_task: dict[str, list[tuple[dict[str, Any], list[dict[str, Any]]]]] = defaultdict(list)
    rejected: list[dict[str, Any]] = []
    for entry in index["candidates"]:
        item = read_json(inbox / entry["path"] / "item.json", default={}) or {}
        attrs, reason = _attributes(item)
        base = {"legacy_item_id": item["legacy_item_id"], "search_id": item["search_id"], "title": item["title"],
                "total_eur": item["total_eur"], "ebay_url": item["ebay_url"]}
        if reason:
            rejected.append({**base, "category": "technik", "reason": f"{reason} (Demo-KI).", "attributes": attrs})
        else:
            by_task[item["search_id"]].append((item, attrs))

    out_items = []
    for search_id, entries in by_task.items():
        entries.sort(key=lambda e: (sum(a["rating"] == "bad" for a in e[1]),
                                    (e[0].get("unit_price") or {}).get("value") or e[0]["total_eur"] or 9e9))
        for item, _ in entries[max_per_task:]:
            rejected.append({"legacy_item_id": item["legacy_item_id"], "search_id": search_id, "title": item["title"],
                             "total_eur": item["total_eur"], "category": "preis",
                             "reason": f"Nicht unter den besten {max_per_task} (Demo-KI)."})
        for rank, (item, attrs) in enumerate(entries[:max_per_task], start=1):
            bad = any(a["rating"] == "bad" for a in attrs)
            out_items.append({
                "rank": rank,
                "legacy_item_id": item["legacy_item_id"],
                "search_id": search_id,
                "title": item["title"],
                "ebay_url": item["ebay_url"],
                "total_eur": item["total_eur"],
                "unit_price": item.get("unit_price"),
                "is_auction": item["is_auction"],
                "ends_at": item["ends_at"],
                "verdict": "kaufen" if rank <= 3 and not bad else "beobachten",
                "score": max(40, 95 - rank * 6 - (15 if bad else 0)),
                "headline": "Bester Preis mit soliden Eckdaten" if rank == 1 else "Solides Angebot",
                "reasoning": "Demo-Begründung: günstiger Preis im Vergleich, Angaben plausibel, Verkäufer gut bewertet.",
                "attributes": attrs,
                "risks": [] if item.get("returns_accepted") else ["Keine Rücknahme"],
            })
            imgs = item.get("images") or []
            if imgs:
                dest = root / "gems" / day / item["legacy_item_id"]
                dest.mkdir(parents=True, exist_ok=True)
                shutil.copy(inbox / item["legacy_item_id"] / imgs[0], dest / imgs[0])

    stamp = datetime.now().astimezone().isoformat(timespec="seconds")
    write_json(root / "gems" / f"{day}.json",
               {"date": day, "analyzed_at": stamp, "source": f"inbox/{day}", "items": out_items})
    md = [f"# Empfehlungen {day} (Demo)", ""]
    for g in out_items:
        md.append(f"- [{g['search_id']} #{g['rank']}] [{g['title']}]({g['ebay_url']}) – {g['total_eur']:.2f} € – {g['verdict']}")
    (root / "gems" / f"{day}.md").write_text("\n".join(md) + "\n", encoding="utf-8")
    write_json(root / "rejected" / f"{day}.json", {"date": day, "analyzed_at": stamp, "items": rejected})
    shutil.rmtree(inbox)


DEMO_EXTRA_TASKS = [
    {"id": "waschmaschine", "label": "Waschmaschine bis 400 €", "queries": ["waschmaschine 8kg"],
     "category_ids": ["71256"], "category_names": ["Waschmaschinen"], "profile": "allgemein",
     "price_min_eur": 20, "price_max_eur": 600, "detail_candidates": 8, "require_known_brand": False,
     "notes": "Mind. Effizienzklasse B, nicht älter als 2018, Abholung im Umkreis ok."},
    {"id": "golf_7", "label": "VW Golf 7", "queries": ["golf 7"], "category_ids": ["9801"],
     "category_names": ["Autos"], "profile": "allgemein", "price_min_eur": 20, "price_max_eur": 18000,
     "detail_candidates": 8, "require_known_brand": False, "ends_on": "2027-03-31",
     "notes": "Unter 150.000 km, unfallfrei, HU mindestens 1 Jahr."},
]
