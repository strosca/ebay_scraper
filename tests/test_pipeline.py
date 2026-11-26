"""Ende-zu-Ende mit Mock-Client: fetch → inbox, State, Demo-KI, erneuter Lauf, Aufräumen."""

from __future__ import annotations

import dataclasses
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from ebay_scraper.config import Config
from ebay_scraper.fetch import run_fetch
from ebay_scraper.jsonio import read_json
from ebay_scraper.mock import MockEbayClient, mock_image_fetcher, simulate_ai
from ebay_scraper.search import build_params
from ebay_scraper.storage import SeenStore, cleanup
from ebay_scraper.tasks import load_tasks, spec_from_dict

DAY1, DAY2 = date(2026, 11, 24), date(2026, 11, 25)


def _run(config: Config, day: date) -> object:
    return run_fetch(config, MockEbayClient(), load_tasks(config), day=day, fetch_image=mock_image_fetcher)


def test_fetch_writes_inbox_and_state(config: Config) -> None:
    res = _run(config, DAY1)
    day_dir = config.inbox_dir / DAY1.isoformat()
    index = read_json(day_dir / "index.json")
    assert res.candidates == len(index["candidates"]) > 0
    assert index["api_calls"] == res.api_calls
    assert {t["id"] for t in index["tasks"]} == {"intern_4tb", "extern_4tb", "extern_8tb", "extern_12tb"}
    assert index["max_ranking_per_task"] == 25
    assert index["tasks"][0]["notes"] and index["tasks"][0]["profile"] == "festplatten"

    first = index["candidates"][0]
    item_dir = day_dir / first["path"]
    item = read_json(item_dir / "item.json")
    for key in ("price_eur", "shipping_eur", "coupon", "total_eur", "unit_price", "is_auction", "category_path",
                "ends_at", "seller_type", "returns_accepted", "first_seen", "price_history", "ebay_url",
                "extracted_hints", "raw"):
        assert key in item
    assert item["unit_price"]["unit"] == "€/TB" and "festplatte" in item["extracted_hints"]["kinds"]
    assert (item_dir / "description.txt").read_text(encoding="utf-8").strip()
    assert (item_dir / "img_01.jpg").read_bytes()[:2] == b"\xff\xd8"  # JPEG

    log = read_json(day_dir / "prefilter_log.json")
    reasons = {e["reason"] for e in log["items"]}
    assert {"ssd", "bundle", "caddy", "zu_billig", "mehrere_kapazitaeten", "unbekannte_marke"} <= reasons
    assert not list(config.inbox_dir.glob(".tmp-*"))

    seen = SeenStore(config.state_dir / "seen.json")
    assert seen.get(first["legacy_item_id"])["first_seen"] == DAY1.isoformat()


def test_second_day_skips_rejected_and_keeps_history(config: Config) -> None:
    _run(config, DAY1)
    simulate_ai(config.root, DAY1.isoformat())
    assert not (config.inbox_dir / DAY1.isoformat()).exists()
    rejected = read_json(config.rejected_dir / f"{DAY1}.json")["items"]
    assert rejected

    _run(config, DAY2)
    index = read_json(config.inbox_dir / DAY2.isoformat() / "index.json")
    ids = {c["legacy_item_id"] for c in index["candidates"]}
    assert not ids & {r["legacy_item_id"] for r in rejected}
    log = read_json(config.inbox_dir / DAY2.isoformat() / "prefilter_log.json")["items"]
    assert any(e["reason"] == "bereits_abgelehnt" for e in log)

    c = index["candidates"][0]
    assert c["first_seen"] == DAY1.isoformat() and c["new_today"] is False
    item = read_json(config.inbox_dir / DAY2.isoformat() / c["path"] / "item.json")
    assert [h["date"] for h in item["price_history"]] == [DAY1.isoformat(), DAY2.isoformat()]


def test_failed_build_leaves_no_partial_inbox(config: Config) -> None:
    def broken_fetch(url: str) -> bytes:
        raise KeyboardInterrupt  # simuliert Abbruch mitten im Lauf

    try:
        run_fetch(config, MockEbayClient(), load_tasks(config), day=DAY1, fetch_image=broken_fetch)
    except KeyboardInterrupt:
        pass
    assert not (config.inbox_dir / DAY1.isoformat()).exists()
    assert not list(config.inbox_dir.glob(".tmp-*"))
    assert not (config.state_dir / "seen.json").exists()


def test_build_params(config: Config) -> None:
    spec = load_tasks(config)[0]
    now = datetime(2026, 11, 25, 17, 0, tzinfo=timezone.utc)
    p = build_params(spec, "4TB", "AUCTION", country="DE", now=now, category_id="56083")
    assert p["category_ids"] == "56083" and p["sort"] == "price" and p["limit"] == 100
    f = p["filter"]
    assert "buyingOptions:{AUCTION}" in f and "itemLocationCountry:DE" in f and "deliveryCountry:DE" in f
    assert "price:[20..]" in f and "priceCurrency:EUR" in f
    assert "itemEndDate:[..2026-11-26T17:00:00Z]" in f
    assert "conditionIds" not in f  # alle Zustände gewählt -> kein Filter (Kategorien haben eigene IDs)
    p2 = build_params(spec, "4TB", "FIXED_PRICE", country="DE", now=now)
    assert "itemEndDate" not in p2["filter"] and "category_ids" not in p2
    used = dataclasses.replace(spec, conditions=["used"])
    assert "conditionIds:{2750|3000|4000|5000|6000}" in build_params(
        used, "x", "FIXED_PRICE", country="DE", now=now)["filter"]


def test_multiple_categories_and_expired_tasks(config: Config) -> None:
    multi = spec_from_dict({"id": "multi", "label": "M", "queries": "4TB", "category_ids": ["56083", "131553"],
                            "buying_options": ["FIXED_PRICE"], "profile": "festplatten", "detail_candidates": 2})
    expired = spec_from_dict({"id": "old", "label": "Alt", "queries": "golf 7", "ends_on": "2026-01-01"})
    res = run_fetch(config, MockEbayClient(), [multi, expired], day=DAY2, fetch_image=mock_image_fetcher)
    index = read_json(config.inbox_dir / DAY2.isoformat() / "index.json")
    assert [t["id"] for t in index["tasks"]] == ["multi"]
    assert res.api_calls == 2 + 2  # 2 Kategorien × 1 Begriff × 1 Format + 2 Detailabrufe


def test_general_task_end_to_end(config: Config) -> None:
    from ebay_scraper.mock import DEMO_EXTRA_TASKS

    tasks = [spec_from_dict(t) for t in DEMO_EXTRA_TASKS]
    run_fetch(config, MockEbayClient(), tasks, day=DAY1, fetch_image=mock_image_fetcher)
    day_dir = config.inbox_dir / DAY1.isoformat()
    index = read_json(day_dir / "index.json")
    by_task = {c["search_id"] for c in index["candidates"]}
    assert by_task == {"waschmaschine", "golf_7"}
    reasons = {(e["search_id"], e["reason"]) for e in read_json(day_dir / "prefilter_log.json")["items"]}
    assert ("waschmaschine", "verdaechtig_billig") in reasons and ("golf_7", "ersatzteile") in reasons
    car = next(c for c in index["candidates"] if c["search_id"] == "golf_7")
    item = read_json(day_dir / car["path"] / "item.json")
    assert item["unit_price"] is None and item["extracted_hints"]["kinds"] == ["fahrzeug"]

    simulate_ai(config.root, DAY1.isoformat(), max_per_task=3)
    gems = read_json(config.gems_dir / f"{DAY1}.json")["items"]
    for tid in ("waschmaschine", "golf_7"):
        ranks = [g["rank"] for g in gems if g["search_id"] == tid]
        assert ranks == [1, 2, 3]
    assert all(g["attributes"] for g in gems if g["search_id"] == "waschmaschine")


def test_cleanup(tmp_path: Path) -> None:
    inbox, gems, rej = tmp_path / "inbox", tmp_path / "gems", tmp_path / "rejected"
    today = date(2026, 11, 25)
    old_day, new_day = (today - timedelta(days=4)).isoformat(), (today - timedelta(days=1)).isoformat()
    (inbox / old_day).mkdir(parents=True)
    (inbox / new_day).mkdir(parents=True)
    old_img_day = (today - timedelta(days=15)).isoformat()
    for base in (gems, rej):
        (base / old_img_day / "123").mkdir(parents=True)
        (base / old_img_day / "123" / "img_01.jpg").write_bytes(b"x" * 10)
        (base / f"{old_img_day}.json").write_text("{}")
        (base / new_day / "456").mkdir(parents=True)
        (base / new_day / "456" / "img_01.jpg").write_bytes(b"x")
    stats = cleanup(inbox, [gems, rej], today, inbox_days=3, image_days=14)
    assert stats.inbox_dirs_removed == 1 and stats.images_removed == 2
    assert not (inbox / old_day).exists() and (inbox / new_day).exists()
    assert (gems / f"{old_img_day}.json").exists()            # JSON bleibt
    assert not (gems / old_img_day).exists()                   # leere Ordner weg
    assert (gems / new_day / "456" / "img_01.jpg").exists()


def test_cleanup_dry_run(tmp_path: Path) -> None:
    (tmp_path / "inbox" / "2020-01-01").mkdir(parents=True)
    stats = cleanup(tmp_path / "inbox", [], date(2026, 1, 1), inbox_days=3, image_days=14, dry_run=True)
    assert stats.inbox_dirs_removed == 1 and (tmp_path / "inbox" / "2020-01-01").exists()
