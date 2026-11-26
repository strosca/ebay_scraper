from __future__ import annotations

import importlib.util
import json
import shutil
from datetime import date

from ebay_scraper.config import REPO_ROOT, Config
from ebay_scraper.fetch import run_fetch
from ebay_scraper.mock import DEMO_EXTRA_TASKS, MockEbayClient, mock_image_fetcher, simulate_ai
from ebay_scraper.tasks import load_tasks, spec_from_dict

_spec = importlib.util.spec_from_file_location("validate_results", REPO_ROOT / "scripts" / "validate_results.py")
validate = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(validate)  # type: ignore[union-attr]

DAY = "2026-11-24"


def _prepare(config: Config) -> None:
    tasks = load_tasks(config) + [spec_from_dict(t) for t in DEMO_EXTRA_TASKS]
    run_fetch(config, MockEbayClient(), tasks, day=date.fromisoformat(DAY), fetch_image=mock_image_fetcher)
    index = (config.inbox_dir / DAY / "index.json").read_text(encoding="utf-8")
    simulate_ai(config.root, DAY, max_per_task=3)
    # inbox-Index wiederherstellen, damit die Vollständigkeitsprüfung greift
    (config.inbox_dir / DAY).mkdir(parents=True)
    (config.inbox_dir / DAY / "index.json").write_text(index, encoding="utf-8")


def test_demo_ai_output_is_valid(config: Config) -> None:
    _prepare(config)
    assert validate.validate_day(DAY, config.root) == []


def test_detects_missing_and_bad_entries(config: Config) -> None:
    _prepare(config)
    path = config.rejected_dir / f"{DAY}.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    dropped = data["items"].pop(0)
    path.write_text(json.dumps(data), encoding="utf-8")

    gems_path = config.gems_dir / f"{DAY}.json"
    gems = json.loads(gems_path.read_text(encoding="utf-8"))
    gems["items"][0]["verdict"] = "vielleicht"
    gems["items"][1]["rank"] = 7
    gems["items"][2]["attributes"] = [{"label": "Km", "value": "1", "rating": "super"}]
    gems_path.write_text(json.dumps(gems), encoding="utf-8")

    errors = "\n".join(validate.validate_day(DAY, config.root))
    assert dropped["legacy_item_id"] in errors
    assert "verdict" in errors and "Ränge" in errors and "rating" in errors


def test_missing_files(config: Config) -> None:
    errors = validate.validate_day("2020-01-01", config.root)
    assert any("gems/2020-01-01.json fehlt" in e for e in errors)
    assert any("rejected/2020-01-01.json fehlt" in e for e in errors)
