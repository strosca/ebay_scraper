from __future__ import annotations

from datetime import date
from typing import Any

import pytest

from ebay_scraper.config import Config, Profile
from ebay_scraper.filters import (capacity_from_queries, check_item, detect_brand, detect_capacities, min_price_for,
                                  prefilter, select_candidates)
from ebay_scraper.tasks import SearchSpec, spec_from_dict


def summary(title: str, price: float = 60.0, ship: float = 0.0, *, auction: bool = False,
            cond: str = "Gebraucht", cond_id: str = "3000", lid: str = "1") -> dict[str, Any]:
    item: dict[str, Any] = {
        "itemId": f"v1|{lid}|0", "legacyItemId": lid, "title": title, "condition": cond, "conditionId": cond_id,
        "price": {"value": str(price), "currency": "EUR"},
        "buyingOptions": ["AUCTION"] if auction else ["FIXED_PRICE"],
        "shippingOptions": [{"shippingCost": {"value": str(ship), "currency": "EUR"}}],
    }
    if auction:
        item["currentBidPrice"] = {"value": str(price), "currency": "EUR"}
    return item


@pytest.fixture
def hdd(config: Config) -> Profile:
    return config.prefilter.profiles["festplatten"]


@pytest.fixture
def general(config: Config) -> Profile:
    return config.prefilter.profiles["allgemein"]


@pytest.fixture
def spec4() -> SearchSpec:
    return SearchSpec(id="t", label="4 TB", queries=["4TB"], profile="festplatten")


# --------------------------------------------------------------------------- Kapazität (Profil Festplatten)


@pytest.mark.parametrize("text,expected", [
    ("Seagate IronWolf 4TB NAS", [4.0]),
    ("WD Red 4 TB 3,5 Zoll", [4.0]),
    ("Toshiba 4000GB SATA", [4.0]),
    ("HGST 4,0 TB Ultrastar", [4.0]),
    ("Seagate 12TB Exos", [12.0]),
    ("WD 4TB 256MB Cache 5400rpm", [4.0]),
    ("1TB 2TB 4TB externe Festplatte", [1.0, 2.0, 4.0]),
    ("Seagate ST4000DM004 Barracuda", []),
    ("WD Elements 4TB USB 3.0 inkl. 3.5\" Gehäuse", [4.0]),
    ("SSHD 1TB 8GB Flash", [1.0]),
])
def test_detect_capacities(text: str, expected: list[float]) -> None:
    assert detect_capacities(text) == expected


def test_capacity_from_queries() -> None:
    assert capacity_from_queries(SearchSpec(id="a", label="a", queries=["festplatte", "8tb hdd sata"])) == 8
    assert capacity_from_queries(SearchSpec(id="a", label="a", queries=["waschmaschine"])) is None


def test_min_price_for() -> None:
    table = {4.0: 45.0, 8.0: 80.0, 12.0: 110.0}
    assert min_price_for(4, table) == 45
    assert min_price_for(6, table) == 45
    assert min_price_for(16, table) == 110
    assert min_price_for(2, table) is None
    assert min_price_for(None, table) is None


def test_detect_brand(hdd: Profile) -> None:
    assert detect_brand("WD Red Plus 4TB", hdd.brands) == "Western Digital"
    assert detect_brand("Western Digital Elements 4TB", hdd.brands) == "Western Digital"
    assert detect_brand("HGST Ultrastar 4TB", hdd.brands) == "HGST/Hitachi"
    assert detect_brand("HP 4TB SATA 7.2K", hdd.brands) == "HP/HPE"
    assert detect_brand("Xytronic 4TB", hdd.brands) is None


# --------------------------------------------------------------------------- Regeln


@pytest.mark.parametrize("title,reason", [
    ("WD Blue 4TB defekt", "defekt"),
    ("Seagate 4TB als Ersatzteil", "ersatzteile"),
    ("Toshiba 4TB für Bastler", "bastler"),
    ("Seagate SAS 4TB ST4000NM0025", "sas"),
    ("Samsung 870 QVO SSD 4TB", "ssd"),
    ("Seagate 4TB NVMe M.2", "ssd"),
    ("Leergehäuse für 4TB Seagate", "leergehaeuse"),
    ("WD My Book 4TB Gehäuse ohne Festplatte", "ohne_festplatte"),
    ("HP Caddy für 4TB", "caddy"),
    ("Dell Einbaurahmen 4TB", "rahmen"),
    ("SATA Adapter für Seagate 4TB", "adapter"),
    ("SATA Kabel Seagate 4TB", "kabel"),
    ("Synology NAS-Gehäuse 4TB", "nas_gehaeuse"),
    ("2x 4TB Seagate Barracuda", "bundle"),
    ("Seagate 4TB 3 Stück", "bundle"),
    ("1TB 2TB 4TB Seagate externe Festplatte", "mehrere_kapazitaeten"),
    ("Seagate Exos 12TB", "kapazitaet_passt_nicht"),
    ("Xytronic 4TB Festplatte", "unbekannte_marke"),
])
def test_hdd_profile_reasons(hdd: Profile, spec4: SearchSpec, title: str, reason: str) -> None:
    verdict = check_item(summary(title), spec4, hdd)
    assert verdict is not None and verdict[0] == reason


@pytest.mark.parametrize("title", [
    "Seagate IronWolf 4TB ST4000VN008 SATA",
    "WD Elements 4TB inkl. USB-Kabel",
    "Toshiba Canvio 4TB mit Kabel",
    "Intenso 4TB extern inkl. Netzteil Adapter",
    "Seagate Basic 4TB Sassenberg",
])
def test_hdd_profile_keeps_good(hdd: Profile, spec4: SearchSpec, title: str) -> None:
    assert check_item(summary(title), spec4, hdd) is None


@pytest.mark.parametrize("title,reason", [
    ("Waschmaschine Bosch defekt", "defekt"),
    ("Golf 7 Motor Ersatzteile", "ersatzteile"),
    ("iPhone 15 Attrappe Dummy", "attrappe"),
    ("PS5 nur OVP Karton", "attrappe"),
    ("Suche Waschmaschine", "gesuch"),
    ("Fahrrad nur Tausch", "tausch"),
])
def test_general_profile_reasons(general: Profile, title: str, reason: str) -> None:
    spec = SearchSpec(id="g", label="g", queries=["x"])
    assert check_item(summary(title), spec, general)[0] == reason


def test_general_profile_has_no_hdd_rules(general: Profile) -> None:
    spec = SearchSpec(id="g", label="g", queries=["iphone 15"])
    for title in ("iPhone 15 128GB inkl. Kabel", "Samsung SSD 1TB", "Xyz-Marke Waschmaschine", "1TB 2TB Paket"):
        assert check_item(summary(title), spec, general) is None


def test_defect_condition_id(general: Profile) -> None:
    spec = SearchSpec(id="g", label="g", queries=["x"])
    assert check_item(summary("Bosch Waschmaschine", cond="Als Ersatzteil", cond_id="7000"), spec, general)[0] == "defekt"


def test_too_cheap_hdd_not_for_auctions(hdd: Profile, spec4: SearchSpec) -> None:
    assert check_item(summary("Seagate 4TB", 40, 0), spec4, hdd)[0] == "zu_billig"
    assert check_item(summary("Seagate 4TB", 40, 6), spec4, hdd) is None
    assert check_item(summary("Seagate 4TB", 5, 0, auction=True), spec4, hdd) is None


def test_extra_excludes_and_brand_toggle(hdd: Profile) -> None:
    spec = SearchSpec(id="t", label="t", queries=["4tb"], profile="festplatten", require_known_brand=False,
                      extra_excludes=["Green"])
    assert check_item(summary("Xytronic 4TB"), spec, hdd) is None
    assert check_item(summary("WD Green 4TB"), spec, hdd)[0] == "eigenes_ausschlusswort"


def test_median_cheap_check(config: Config) -> None:
    spec = SearchSpec(id="w", label="w", queries=["waschmaschine"])
    items = [summary(f"Waschmaschine {i}", 300 + i * 10, lid=str(i)) for i in range(8)]
    items.append(summary("Waschmaschine neu nur 49 Euro", 49, lid="cheap"))
    items.append(summary("Waschmaschine Auktion", 5, auction=True, lid="auct"))
    res = prefilter(items, spec, config.prefilter)
    rejected = {r["legacy_item_id"]: r["reason"] for r in res.rejected}
    assert rejected == {"cheap": "verdaechtig_billig"}
    assert "auct" in {i["legacyItemId"] for i in res.kept}


def test_median_check_needs_enough_results(config: Config) -> None:
    spec = SearchSpec(id="w", label="w", queries=["x"])
    items = [summary("A", 300, lid="1"), summary("B", 20, lid="2")]
    assert len(prefilter(items, spec, config.prefilter).kept) == 2


def test_prefilter_split(config: Config, spec4: SearchSpec) -> None:
    res = prefilter([summary("Seagate 4TB", lid="1"), summary("SSD 4TB Samsung", lid="2")], spec4, config.prefilter)
    assert [i["legacyItemId"] for i in res.kept] == ["1"]
    assert res.rejected[0]["reason"] == "ssd" and res.rejected[0]["legacy_item_id"] == "2"
    assert res.kept[0]["_brand"] == "Seagate"


def test_select_candidates_limits_auctions() -> None:
    fixed = [summary(f"F{i}", 50 + i, lid=f"f{i}") for i in range(10)]
    auctions = [summary(f"A{i}", 1 + i, auction=True, lid=f"a{i}") for i in range(10)]
    chosen = select_candidates(fixed + auctions, 8)
    assert len(chosen) == 8
    assert sum(1 for c in chosen if c["legacyItemId"].startswith("a")) == 2
    chosen = select_candidates(fixed[:2] + auctions, 8)
    assert len(chosen) == 8 and sum(1 for c in chosen if c["legacyItemId"].startswith("f")) == 2


# --------------------------------------------------------------------------- Aufträge


def test_task_end_date() -> None:
    spec = spec_from_dict({"label": "x", "queries": "x", "ends_on": "2026-12-31"})
    assert spec.is_active(date(2026, 12, 31)) and not spec.is_expired(date(2026, 12, 31))
    assert spec.is_expired(date(2027, 1, 1)) and not spec.is_active(date(2027, 1, 1))
    assert spec_from_dict({"label": "x", "queries": "x"}).is_active(date(2099, 1, 1))


def test_task_categories_and_calls() -> None:
    spec = spec_from_dict({"label": "x", "queries": "a\nb", "category_ids": ["1", "2"], "category_names": ["Eins"],
                           "buying_options": ["FIXED_PRICE", "AUCTION"], "detail_candidates": 5})
    assert spec.category_names == ["Eins", ""] and spec.category_label(1) == "Kategorie 2"
    assert spec.estimated_calls() == 2 * 2 * 2 + 5
