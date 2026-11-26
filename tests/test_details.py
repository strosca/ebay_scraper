from __future__ import annotations

import io

import pytest
from PIL import Image

from ebay_scraper.details import (best_coupon, best_shipping, build_item, compute_total, html_to_text, image_urls,
                                  upgrade_image_url)
from ebay_scraper.hints import detect_kinds, extract_hints, hint_value
from ebay_scraper.images import process_image


def hv(hints: dict, key: str):  # kleine Abkürzung
    return hint_value(hints, key)


# --------------------------------------------------------------------------- Preise & Gutscheine


def test_best_shipping_takes_cheapest() -> None:
    raw = {"shippingOptions": [{"shippingCost": {"value": "6.99"}}, {"shippingCost": {"value": "4.50"}},
                               {"shippingCostType": "CALCULATED"}]}
    assert best_shipping(raw) == 4.5
    assert best_shipping({}) is None


def test_coupon_amount_and_percent() -> None:
    raw = {"availableCoupons": [
        {"redemptionCode": "A", "discountAmount": {"value": "5.00"}, "message": "5 € sparen"},
        {"redemptionCode": "B", "message": "10 % Rabatt auf alles",
         "constraint": {"expirationDate": "2026-12-01T00:00:00.000Z"}},
    ]}
    c = best_coupon(raw, 80.0)
    assert c["code"] == "B" and c["amount_eur"] == 8.0 and c["percent"] == 10.0
    assert c["expires_at"] == "2026-12-01T00:00:00.000Z"
    assert best_coupon(raw, 40.0)["code"] == "A"
    assert best_coupon({}, 50.0) is None


def test_compute_total() -> None:
    assert compute_total(55.10, 4.99, {"amount_eur": 5.0}) == 55.09
    assert compute_total(50, None, None) == 50
    assert compute_total(3, 0, {"amount_eur": 5}) == 0
    assert compute_total(None, 5, None) is None


def test_build_item_hdd_with_unit_price() -> None:
    raw = {
        "itemId": "v1|123|0", "legacyItemId": "123", "title": "Seagate IronWolf 4TB ST4000VN008",
        "buyingOptions": ["AUCTION"], "price": {"value": "1.00"}, "currentBidPrice": {"value": "40.00"},
        "bidCount": 4, "itemEndDate": "2026-11-26T17:00:00.000Z",
        "shippingOptions": [{"shippingCost": {"value": "5.00"}}],
        "seller": {"username": "x", "feedbackScore": 10, "feedbackPercentage": "100", "sellerAccountType": "INDIVIDUAL"},
        "returnTerms": {"returnsAccepted": False},
        "description": "<p>Betriebsstunden: 1.234</p>",
        "itemWebUrl": "https://www.ebay.de/itm/123",
        "categoryPath": "Computer, Tablets & Netzwerk|Laufwerke & Speichermedien|Festplatten|Interne Festplatten",
    }
    item, text = build_item(raw, search_id="s", search_label="S", unit="TB", wanted_capacity=4, brand="Seagate",
                            first_seen="2026-11-20", price_history=[])
    assert item["is_auction"] and item["price_eur"] == 40.0 and item["total_eur"] == 45.0
    assert item["unit_price"] == {"value": 11.25, "unit": "€/TB", "quantity": 4.0}
    assert item["seller_type"] == "INDIVIDUAL" and item["returns_accepted"] is False
    assert "festplatte" in item["extracted_hints"]["kinds"]
    assert hv(item["extracted_hints"], "power_on_hours") == 1234
    assert hv(item["extracted_hints"], "model_number") == "ST4000VN008"
    assert text == "Betriebsstunden: 1.234"


def test_build_item_general_has_no_unit_price() -> None:
    raw = {"legacyItemId": "9", "title": "Bosch Waschmaschine 8 kg", "price": {"value": "300"},
           "categoryPath": "Haushaltsgeräte|Waschen & Trocknen|Waschmaschinen",
           "localizedAspects": [{"name": "Energieeffizienzklasse", "value": "A"}, {"name": "Marke", "value": "Bosch"}]}
    item, _ = build_item(raw, search_id="w", search_label="W", first_seen="x", price_history=[])
    assert item["unit_price"] is None and item["total_eur"] == 300
    assert item["extracted_hints"]["kinds"] == ["haushaltsgeraet"]
    assert hv(item["extracted_hints"], "energy_class") == "A"
    assert hv(item["extracted_hints"], "brand") == "Bosch"


# --------------------------------------------------------------------------- Produktart


@pytest.mark.parametrize("path,aspects,text,kinds", [
    ("Computer|Laufwerke & Speichermedien|Festplatten|Interne Festplatten", {}, "", ["festplatte"]),
    ("Auto & Motorrad: Fahrzeuge|Autos", {}, "", ["fahrzeug"]),
    ("Haushaltsgeräte|Waschen & Trocknen|Waschmaschinen", {}, "", ["haushaltsgeraet"]),
    ("", {"Kilometerstand": "100.000 km"}, "", ["fahrzeug"]),
    ("", {"Schleuderdrehzahl": "1400"}, "", ["haushaltsgeraet"]),
    ("Handys & Kommunikation|Handys & Smartphones", {"Marke": "Apple"}, "iPhone 15", []),
])
def test_detect_kinds(path: str, aspects: dict, text: str, kinds: list[str]) -> None:
    assert detect_kinds(path, aspects, text) == kinds


# --------------------------------------------------------------------------- Festplatte


@pytest.mark.parametrize("text,key,value", [
    ("Betriebsstunden: 12.345", "power_on_hours", 12345),
    ("Power On Hours 23456", "power_on_hours", 23456),
    ("Power-On Hours: 8,123", "power_on_hours", 8123),
    ("Die Platte hat nur 1.500 Betriebsstunden", "power_on_hours", 1500),
    ("Laufzeit 4200 h", "power_on_hours", 4200),
    ("POH: 999", "power_on_hours", 999),
    ("Einschaltvorgänge: 87", "power_cycles", 87),
    ("Power Cycle Count 412", "power_cycles", 412),
    ("Reallocated Sectors Count: 0", "reallocated_sectors", 0),
    ("Wiederzugewiesene Sektoren: 8", "reallocated_sectors", 8),
    ("Current Pending Sector: 2", "pending_sectors", 2),
    ("schwebende Sektoren 0", "pending_sectors", 0),
    ("Offline Uncorrectable: 0", "uncorrectable_sectors", 0),
    ("Uncorrectable Sector Count = 3", "uncorrectable_sectors", 3),
    ("Generalüberholt, 0 defekte Sektoren", "bad_sectors", 0),
    ("keine fehlerhaften Sektoren", "bad_sectors", 0),
])
def test_hdd_hints(text: str, key: str, value: int) -> None:
    assert hv(extract_hints("HDD", text, {}, force_kinds=["festplatte"]), key) == value


def test_hdd_bad_values_flagged() -> None:
    hints = extract_hints("HDD", "Current Pending Sector: 2\nReallocated: 0", {}, force_kinds=["festplatte"])
    flags = {f["key"]: f["flag"] for f in hints["fields"]}
    assert flags["pending_sectors"] == "bad"


def test_hdd_hints_absent() -> None:
    h = extract_hints("Festplatte", "Laufzeit 2 Jahre, sehr gut", {}, force_kinds=["festplatte"])
    assert hv(h, "power_on_hours") is None and hv(h, "reallocated_sectors") is None


@pytest.mark.parametrize("text,model", [
    ("Seagate IronWolf ST4000VN008", "ST4000VN008"),
    ("WD Red WD40EFRX-68N32N0", "WD40EFRX-68N32N0"),
    ("wd40efzx", "WD40EFZX"),
    ("HGST HUS726040ALE610", "HUS726040ALE610"),
    ("Toshiba MG04ACA400E", "MG04ACA400E"),
    ("Toshiba N300 HDWQ140UZSVA", "HDWQ140UZSVA"),
])
def test_hdd_model_number(text: str, model: str) -> None:
    assert hv(extract_hints(text, "", {}, force_kinds=["festplatte"]), "model_number") == model


@pytest.mark.parametrize("text,rec", [
    ("CMR-Platte für NAS", "CMR"), ("PMR Technologie", "CMR"), ("Aufzeichnung: SMR", "SMR"),
    ("Shingled Magnetic Recording", "SMR"), ("kein Hinweis", None), ("CMR, nicht SMR", "unklar"),
])
def test_recording(text: str, rec: str | None) -> None:
    assert hv(extract_hints("HDD", text, {}, force_kinds=["festplatte"]), "recording") == rec


# --------------------------------------------------------------------------- Fahrzeug & Haushalt & allgemein


def test_vehicle_hints_from_aspects_and_text() -> None:
    h = extract_hints("VW Golf 7 1.4 TSI 125 PS", "Unfallfrei, HU bis 05/2026.",
                      {"Kilometerstand": "98.500 km", "Erstzulassung": "03/2016", "Kraftstoff": "Benzin"},
                      category_path="Auto & Motorrad: Fahrzeuge|Autos")
    assert hv(h, "mileage_km") == 98500 and hv(h, "first_registration") == "03/2016"
    assert hv(h, "inspection_until") == "05/2026" and hv(h, "fuel") == "Benzin"
    assert hv(h, "power") == "125 PS" and hv(h, "accident_free") is True


def test_vehicle_hints_text_only() -> None:
    h = extract_hints("Golf 7", "EZ 2014, 198.000 km, Hagelschaden", {}, force_kinds=["fahrzeug"])
    assert hv(h, "mileage_km") == 198000 and hv(h, "first_registration") == "2014"
    assert hv(h, "accident_damage") is True


def test_appliance_hints() -> None:
    h = extract_hints("AEG Waschmaschine 7 kg 1400 U/min", "Energieeffizienzklasse A+++, Baujahr 2016", {},
                      force_kinds=["haushaltsgeraet"])
    assert hv(h, "energy_class") == "A+++" and hv(h, "capacity") == "7 kg"
    assert hv(h, "spin_rpm") == "1400 U/min" and hv(h, "year") == "2016"


def test_general_hints() -> None:
    h = extract_hints("iPhone 15 OVP", "Noch 18 Monate Garantie, Rechnung vorhanden.",
                      {"Marke": "Apple", "Modell": "iPhone 15", "Herstellernummer": "MTP03ZD/A"})
    assert h["kinds"] == []
    assert hv(h, "brand") == "Apple" and hv(h, "model") == "iPhone 15" and hv(h, "mpn") == "MTP03ZD/A"
    assert hv(h, "warranty") == "18 Monate" and hv(h, "invoice") is True and hv(h, "original_packaging") is True


def test_html_to_text() -> None:
    html = "<style>p{}</style><p><b>Titel</b></p>\n<p>A:<br>\nB</p><ul><li>x</li><li>y</li></ul>&amp;&nbsp;Co"
    assert html_to_text(html) == "Titel\n\nA:\nB\n\nx\ny\n& Co"
    assert html_to_text(None) == ""


# --------------------------------------------------------------------------- Bilder


def test_upgrade_image_url() -> None:
    assert upgrade_image_url("https://i.ebayimg.com/images/g/abc/s-l500.jpg") == \
        "https://i.ebayimg.com/images/g/abc/s-l1600.jpg"
    assert upgrade_image_url("https://i.ebayimg.com/images/g/abc/s-l225.webp?x=1") == \
        "https://i.ebayimg.com/images/g/abc/s-l1600.jpg"


def test_image_urls_filters_hosts_and_dupes() -> None:
    raw = {"image": {"imageUrl": "https://i.ebayimg.com/images/g/a/s-l500.jpg"},
           "additionalImages": [{"imageUrl": "https://i.ebayimg.com/images/g/a/s-l225.jpg"},
                                {"imageUrl": "https://evil.example.com/x.jpg"},
                                {"imageUrl": "https://i.ebayimg.com/images/g/b/s-l500.jpg"}]}
    urls = image_urls(raw, 8)
    assert [u for u, _ in urls] == ["https://i.ebayimg.com/images/g/a/s-l1600.jpg",
                                    "https://i.ebayimg.com/images/g/b/s-l1600.jpg"]
    assert len(image_urls(raw, 1)) == 1


def test_process_image_resizes_and_strips_exif() -> None:
    img = Image.new("RGB", (3200, 1200), "red")
    exif = Image.Exif()
    exif[0x010F] = "Kamera-Hersteller"
    buf = io.BytesIO()
    img.save(buf, "JPEG", exif=exif)
    out = Image.open(io.BytesIO(process_image(buf.getvalue(), max_side=1600, quality=80)))
    assert out.size == (1600, 600) and out.format == "JPEG"
    assert not out.getexif()


def test_process_image_never_upscales() -> None:
    buf = io.BytesIO()
    Image.new("RGBA", (300, 200), (0, 0, 0, 0)).save(buf, "PNG")
    out = Image.open(io.BytesIO(process_image(buf.getvalue(), max_side=1600, quality=80)))
    assert out.size == (300, 200) and out.mode == "RGB"
