from __future__ import annotations

from pathlib import Path

import pytest

from ebay_scraper.config import Config, ConfigError, load_config


def test_config_loads(config: Config) -> None:
    ids = [s.id for s in config.searches]
    assert ids == ["intern_4tb", "extern_4tb", "extern_8tb", "extern_12tb"]
    assert config.searches[0].category_ids == ["56083"]
    assert config.searches[0].category_names == ["Interne Festplatten"]
    assert config.searches[0].profile == "festplatten"
    assert config.searches[2].detail_candidates == 5
    assert config.ranking.max_entries_per_task == 25


def test_profiles_inherit(config: Config) -> None:
    profiles = config.prefilter.profiles
    general = {r.reason for r in profiles["allgemein"].exclude_rules}
    hdd = {r.reason for r in profiles["festplatten"].exclude_rules}
    assert {"defekt", "ersatzteile", "attrappe"} <= general
    assert general < hdd and {"ssd", "sas", "caddy", "kabel"} <= hdd
    assert profiles["festplatten"].capacity_check and profiles["festplatten"].unit == "TB"
    assert profiles["festplatten"].min_price_per_capacity == {4.0: 45.0, 8.0: 80.0, 12.0: 110.0}
    assert not profiles["allgemein"].brands and profiles["festplatten"].brands
    assert config.prefilter.profile("gibtsnicht").name == "allgemein"


def test_exclude_unless(config: Config) -> None:
    rules = {r.reason: r for r in config.prefilter.profiles["festplatten"].exclude_rules}
    kabel = rules["kabel"]

    def excluded(title: str) -> bool:
        return bool(kabel.pattern.search(title)) and not (kabel.unless and kabel.unless.search(title))

    assert excluded("SATA Kabel für 4TB Festplatte")
    assert excluded("USB-Kabel 3.0 für WD Elements 4TB")
    assert not excluded("WD Elements 4TB inkl. USB-Kabel")
    assert not excluded("WD Elements 4TB inkl. USB Kabel")
    assert not excluded("Seagate 4TB extern mit Kabel")
    assert not excluded("Toshiba Canvio 4TB + USB 3.0 Kabel")


def test_unknown_profile_in_search_rejected(tmp_path: Path) -> None:
    (tmp_path / "config.yaml").write_text(
        "searches:\n  - {id: a, label: A, queries: [x], profile: nope}\nprofiles:\n  allgemein: {label: A}\n",
        encoding="utf-8")
    with pytest.raises(ConfigError, match="unbekanntes Profil"):
        load_config(tmp_path / "config.yaml")


def test_profile_cycle_detected(tmp_path: Path) -> None:
    (tmp_path / "config.yaml").write_text(
        "profiles:\n  a: {extends: b}\n  b: {extends: a}\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="Kreis"):
        load_config(tmp_path / "config.yaml")
