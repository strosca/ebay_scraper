from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from ebay_scraper.config import REPO_ROOT, Config, load_config


@pytest.fixture
def config(tmp_path: Path) -> Config:
    """Echte config.yaml, aber in ein temporäres Verzeichnis kopiert (inbox/state/.cache dort)."""
    shutil.copy(REPO_ROOT / "config.yaml", tmp_path / "config.yaml")
    return load_config(tmp_path / "config.yaml")
