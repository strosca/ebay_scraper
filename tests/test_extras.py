"""Marktpreise, Foto-Dubletten, Gesundheitschecks, Push, Abholradius."""

from __future__ import annotations

import io
import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from PIL import Image, ImageDraw

from ebay_scraper import health as health_mod
from ebay_scraper.config import Config
from ebay_scraper.fetch import run_fetch
from ebay_scraper.health import problems, run_checks
from ebay_scraper.jsonio import read_json, write_json
from ebay_scraper.market import MarketStore, compute_stats, delta_pct
from ebay_scraper.mock import MockEbayClient, mock_image_fetcher
from ebay_scraper.notify import send
from ebay_scraper.photos import PhotoIndex, check_items, photo_hash
from ebay_scraper.search import build_params
from ebay_scraper.tasks import load_tasks, spec_from_dict

DAY = date(2026, 11, 24)


# --------------------------------------------------------------------------- Markt


def test_compute_stats_and_delta() -> None:
    st = compute_stats([50, 60, 70, 80, 90], [12.5, 15, 17.5, 20, 22.5], "€/TB")
    assert st["median_eur"] == 70 and st["min_eur"] == 50 and st["count"] == 5
    assert st["p25_eur"] < st["median_eur"] and st["unit_median"] == 17.5
    assert compute_stats([10, 20]) is None                   # zu wenige Werte
    assert delta_pct(56, 70) == -20.0 and delta_pct(None, 70) is None


def test_market_store(tmp_path: Path) -> None:
    store = MarketStore(tmp_path / "m.json")
    for i, med in enumerate([100, 98, 95, 90]):
        store.record("t", (DAY + timedelta(days=i)).isoformat(), {"median_eur": med, "p25_eur": med - 5, "count": 9})
    store.record("t", (DAY + timedelta(days=3)).isoformat(), {"median_eur": 92, "p25_eur": 88, "count": 9})  # ersetzt
    store.save()
    store = MarketStore(tmp_path / "m.json")
    assert [e["median_eur"] for e in store.history("t")] == [100, 98, 95, 92]
    assert store.on("t", (DAY + timedelta(days=10)).isoformat())["median_eur"] == 92   # letzter davor
    assert store.on("t", (DAY - timedelta(days=1)).isoformat()) is None
    assert store.trend_pct("t") == -8.0


def test_fetch_records_market_and_item_delta(config: Config) -> None:
    run_fetch(config, MockEbayClient(), load_tasks(config), day=DAY, fetch_image=mock_image_fetcher)
    market = read_json(config.state_dir / "market.json")["tasks"]
    assert set(market) == {"intern_4tb", "extern_4tb", "extern_8tb", "extern_12tb"}
    entry = market["intern_4tb"][0]
    assert entry["date"] == DAY.isoformat() and entry["unit"] == "€/TB" and entry["count"] >= 3
    index = read_json(config.inbox_dir / DAY.isoformat() / "index.json")
    assert index["tasks"][0]["market"]["median_eur"] == entry["median_eur"]
    item = read_json(config.inbox_dir / DAY.isoformat() / index["candidates"][0]["path"] / "item.json")
    assert item["market"]["delta_pct"] is not None
    digest = (config.inbox_dir / DAY.isoformat() / "digest.md").read_text(encoding="utf-8")
    assert "Vergleich heute: Median" in digest and "ggü. Median" in digest and "Hinweise des Nutzers" in digest


# --------------------------------------------------------------------------- Fotos


def _photo(path: Path, seed: int, size: tuple[int, int] = (800, 600)) -> Path:
    import random

    rnd = random.Random(seed)
    img = Image.new("RGB", size, (rnd.randrange(255), rnd.randrange(255), rnd.randrange(255)))
    d = ImageDraw.Draw(img)
    for _ in range(150):
        x, y = rnd.randrange(size[0]), rnd.randrange(size[1])
        d.ellipse((x, y, x + rnd.randrange(20, 160), y + rnd.randrange(20, 160)),
                  fill=(rnd.randrange(255), rnd.randrange(255), rnd.randrange(255)))
    img.save(path, "JPEG", quality=85)
    return path


def test_photo_hash_same_vs_different(tmp_path: Path) -> None:
    a = _photo(tmp_path / "a.jpg", 1)
    Image.open(a).resize((400, 300)).save(tmp_path / "a_small.jpg", "JPEG", quality=60)
    b = _photo(tmp_path / "b.jpg", 2)
    ha, ha2, hb = photo_hash(a), photo_hash(tmp_path / "a_small.jpg"), photo_hash(b)
    assert (ha ^ ha2).bit_count() <= 10 < (ha ^ hb).bit_count()


def test_flat_images_are_skipped(tmp_path: Path) -> None:
    img = Image.new("RGB", (1200, 800), "white")
    ImageDraw.Draw(img).text((50, 50), "CrystalDiskInfo  Power-On Hours 12345", fill="black")
    img.save(tmp_path / "screen.jpg")
    assert photo_hash(tmp_path / "screen.jpg") is None


def test_check_items_flags_other_sellers_only(tmp_path: Path) -> None:
    dirs = {}
    for lid in ("1", "2", "3"):
        dirs[lid] = tmp_path / lid
        dirs[lid].mkdir()
    _photo(dirs["1"] / "img_01.jpg", 7)
    _photo(dirs["2"] / "img_01.jpg", 7)      # gleiches Foto, anderer Verkäufer
    _photo(dirs["3"] / "img_01.jpg", 7)      # gleiches Foto, gleicher Verkäufer wie 1
    items = [{"legacy_item_id": "1", "images": ["img_01.jpg"], "seller": {"username": "anna"}},
             {"legacy_item_id": "2", "images": ["img_01.jpg"], "seller": {"username": "bob"}},
             {"legacy_item_id": "3", "images": ["img_01.jpg"], "seller": {"username": "anna"}}]
    index = PhotoIndex(tmp_path / "hashes.json")
    dups = check_items(items, dirs, index, DAY.isoformat())
    assert {d["legacy_item_id"] for d in dups["2"]} == {"1", "3"}
    assert {d["legacy_item_id"] for d in dups["1"]} == {"2"}          # 3 ist derselbe Verkäufer
    index.save()
    assert len(PhotoIndex(tmp_path / "hashes.json").entries) == 3


def test_fetch_flags_stolen_photo(config: Config) -> None:
    run_fetch(config, MockEbayClient(), load_tasks(config)[:1], day=DAY, fetch_image=mock_image_fetcher)
    index = read_json(config.inbox_dir / DAY.isoformat() / "index.json")
    flagged = {c["legacy_item_id"] for c in index["candidates"] if c["photo_duplicates"]}
    assert flagged == {"110000040000", "110000040004"}               # IronWolf ↔ Barracuda (geklautes Foto)
    item = read_json(config.inbox_dir / DAY.isoformat() / "110000040004" / "item.json")
    assert item["extracted_hints"]["fields"][0]["key"] == "photo_duplicates"


# --------------------------------------------------------------------------- Gesundheit


@pytest.fixture
def no_cli(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(health_mod, "find_claude", lambda cmd: "/usr/bin/claude")


def _levels(config: Config, now: datetime | None = None) -> dict[str, str]:
    return {c.key: c.level for c in run_checks(config, now=now, demo=True)}


def test_health_fetch_states(config: Config, no_cli: None) -> None:
    assert _levels(config)["fetch"] == "info"
    now = datetime(2026, 11, 25, 19, 0, tzinfo=timezone.utc)
    write_json(config.cache_dir / "last_run.json", {"status": "error", "message": "boom",
                                                    "finished_at": now.isoformat()})
    assert _levels(config, now)["fetch"] == "bad"
    write_json(config.cache_dir / "last_run.json", {"status": "ok", "finished_at": (now - timedelta(hours=30)).isoformat()})
    assert _levels(config, now)["fetch"] == "warn"
    write_json(config.cache_dir / "last_run.json", {"status": "ok", "finished_at": (now - timedelta(hours=1)).isoformat()})
    assert _levels(config, now)["fetch"] == "ok"


def test_health_analysis_states(config: Config, no_cli: None) -> None:
    run_fetch(config, MockEbayClient(), load_tasks(config)[:1], day=DAY, fetch_image=mock_image_fetcher)
    now = datetime(2026, 11, 26, 12, 0, tzinfo=timezone.utc)
    checks = run_checks(config, now=now, demo=True)
    analysis = next(c for c in checks if c.key == "analysis")
    assert analysis.level == "warn" and "2026-11-24" in analysis.detail
    write_json(config.cache_dir / "last_analysis.json", {"status": "error", "message": "Login fehlt"})
    probs = problems(run_checks(config, now=now, demo=True))
    assert probs[0].level == "bad" and "Login" in probs[0].detail


# --------------------------------------------------------------------------- Push


class FakeResp:
    status_code = 200


def test_notify(config: Config) -> None:
    sent: list[dict[str, Any]] = []

    def post(url: str, json: dict, timeout: int) -> FakeResp:  # noqa: A002
        sent.append({"url": url, **json})
        return FakeResp()

    assert send(config, "T", "M", post=post) is False                 # aus (keine URL)
    import dataclasses

    on = dataclasses.replace(config, notify=dataclasses.replace(config.notify, ntfy_url="https://ntfy.sh/radar-xyz"))
    assert send(on, "Titel mit €", "Text ü", priority="high", tags=["warning"], click="https://ebay.de", post=post)
    assert sent[0]["url"] == "https://ntfy.sh/" and sent[0]["topic"] == "radar-xyz"
    assert sent[0]["priority"] == 4 and sent[0]["title"] == "Titel mit €" and sent[0]["click"] == "https://ebay.de"
    bad = dataclasses.replace(config, notify=dataclasses.replace(config.notify, ntfy_url="kein-url"))
    assert send(bad, "T", "M", post=post) is False


# --------------------------------------------------------------------------- Abholradius


def test_pickup_radius_params() -> None:
    spec = spec_from_dict({"label": "W", "queries": "waschmaschine", "pickup_radius_km": "50"})
    now = datetime(2026, 11, 25, tzinfo=timezone.utc)
    f = build_params(spec, "waschmaschine", "FIXED_PRICE", country="DE", now=now, zip_code="10115")["filter"]
    assert "deliveryOptions:{SELLER_ARRANGED_LOCAL_PICKUP}" in f and "pickupPostalCode:10115" in f
    assert "pickupRadius:50" in f and "pickupRadiusUnit:km" in f and "pickupCountry:DE" in f
    assert "deliveryCountry" not in f
    f2 = build_params(spec, "waschmaschine", "FIXED_PRICE", country="DE", now=now, zip_code=None)["filter"]
    assert "pickup" not in f2 and "deliveryCountry:DE" in f2


def test_pickup_radius_validation() -> None:
    from ebay_scraper.tasks import TaskError

    with pytest.raises(TaskError):
        spec_from_dict({"label": "W", "queries": "x", "pickup_radius_km": "1000"})
    assert spec_from_dict({"label": "W", "queries": "x", "pickup_radius_km": ""}).pickup_radius_km is None
