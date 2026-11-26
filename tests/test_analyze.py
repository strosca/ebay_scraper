"""Lokale Claude-Analyse – mit einem Fake-Runner statt der echten CLI."""

from __future__ import annotations

import json
import shutil
import subprocess
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from ebay_scraper import analyze
from ebay_scraper.analyze import build_command, pending_days, render_prompt, run_analysis
from ebay_scraper.config import Config
from ebay_scraper.fetch import run_fetch
from ebay_scraper.jsonio import read_json
from ebay_scraper.mock import MockEbayClient, mock_image_fetcher, simulate_ai
from ebay_scraper.tasks import load_tasks

DAY = date(2026, 11, 24)


@pytest.fixture
def prepared(config: Config, monkeypatch: pytest.MonkeyPatch) -> Config:
    tasks = load_tasks(config)[:1]
    tasks[0].detail_candidates = 3
    run_fetch(config, MockEbayClient(), tasks, day=DAY, fetch_image=mock_image_fetcher)
    (config.root / "prompts").mkdir(exist_ok=True)
    shutil.copy(Path(__file__).resolve().parent.parent / "prompts" / "analyse.md", config.root / "prompts" / "analyse.md")
    monkeypatch.setattr(analyze, "find_claude", lambda cmd: "/usr/bin/claude")
    return config


def _claude_writes_results(config: Config, day: str) -> None:
    """Spielt Claude: schreibt gems/rejected, lässt inbox aber stehen (löscht das Programm)."""
    inbox = config.inbox_dir / day
    backup = config.root / "_backup"
    shutil.copytree(inbox, backup)
    simulate_ai(config.root, day)          # löscht inbox/<day> – wiederherstellen
    shutil.move(str(backup), str(inbox))
    shutil.rmtree(config.gems_dir / day, ignore_errors=True)  # Vorschaubilder kopiert das Programm


class FakeRunner:
    def __init__(self, config: Config, *, write: bool = True, returncode: int = 0, payload: dict | None = None,
                 raise_exc: Exception | None = None, corrupt: bool = False):
        self.config, self.write, self.returncode = config, write, returncode
        self.payload = payload or {"type": "result", "is_error": False, "result": "Fertig.", "num_turns": 7,
                                   "total_cost_usd": 0.1}
        self.raise_exc, self.corrupt = raise_exc, corrupt
        self.calls: list[dict[str, Any]] = []

    def __call__(self, cmd: list[str], **kw: Any) -> subprocess.CompletedProcess:
        self.calls.append({"cmd": cmd, **kw})
        if self.raise_exc:
            raise self.raise_exc
        if self.write:
            for day in pending_days(self.config):
                _claude_writes_results(self.config, day)
                if self.corrupt:
                    path = self.config.rejected_dir / f"{day}.json"
                    data = json.loads(path.read_text(encoding="utf-8"))
                    data["items"] = data["items"][1:]
                    path.write_text(json.dumps(data), encoding="utf-8")
        return subprocess.CompletedProcess(cmd, self.returncode, stdout=json.dumps(self.payload), stderr="")


def test_build_command_is_restricted(config: Config) -> None:
    cmd = build_command(config, "claude")
    assert cmd[:2] == ["claude", "-p"]
    for flag in ("--restricted", "--strict-mcp-config", "--no-session-persistence"):
        assert flag in cmd
    assert cmd[cmd.index("--permission-mode") + 1] == "dontAsk"
    assert cmd[cmd.index("--output-format") + 1] == "json"
    allowed = cmd[cmd.index("--allowedTools") + 1]
    assert "Bash(python3 scripts/validate_results.py *)" in allowed and "WebFetch" not in allowed
    assert "--model" not in cmd


def test_render_prompt(prepared: Config) -> None:
    text = render_prompt(prepared, ["2026-11-24"])
    assert "inbox/2026-11-24/" in text and "digest.md" in text
    assert "{{" not in text and "höchstens 25" in text and "Uhr Ortszeit" in text


def test_successful_run(prepared: Config) -> None:
    runner = FakeRunner(prepared)
    res = run_analysis(prepared, runner=runner)
    assert res.status == "ok" and res.days_ok == ["2026-11-24"] and res.num_turns == 7
    call = runner.calls[0]
    assert call["cwd"] == str(prepared.root) and "inbox/2026-11-24/" in call["input"]
    assert not (prepared.inbox_dir / "2026-11-24").exists()          # aufgeräumt
    previews = list((prepared.gems_dir / "2026-11-24").rglob("*.jpg"))
    assert previews                                                   # Vorschaubilder kopiert
    assert read_json(prepared.cache_dir / "last_analysis.json")["status"] == "ok"


def test_nothing_to_do(config: Config) -> None:
    res = run_analysis(config, runner=FakeRunner(config))
    assert res.status == "nothing"


def test_claude_error_keeps_inbox(prepared: Config) -> None:
    runner = FakeRunner(prepared, write=False, returncode=1,
                        payload={"is_error": True, "result": "Please run /login"})
    res = run_analysis(prepared, runner=runner)
    assert res.status == "error" and "/login" in res.message
    assert (prepared.inbox_dir / "2026-11-24").exists()


def test_timeout_keeps_inbox(prepared: Config) -> None:
    res = run_analysis(prepared, runner=FakeRunner(prepared, raise_exc=subprocess.TimeoutExpired("claude", 1)))
    assert res.status == "error" and "Timeout" in res.message
    assert (prepared.inbox_dir / "2026-11-24").exists()


def test_invalid_result_is_not_taken_over(prepared: Config) -> None:
    res = run_analysis(prepared, runner=FakeRunner(prepared, corrupt=True))
    assert res.status == "error" and "2026-11-24" in res.errors
    assert any("fehlen in gems/rejected" in e for e in res.errors["2026-11-24"])
    assert (prepared.inbox_dir / "2026-11-24").exists()


def test_missing_cli(config: Config, monkeypatch: pytest.MonkeyPatch) -> None:
    run_fetch(config, MockEbayClient(), load_tasks(config)[:1], day=DAY, fetch_image=mock_image_fetcher)
    monkeypatch.setattr(analyze, "find_claude", lambda cmd: None)
    res = run_analysis(config, runner=FakeRunner(config))
    assert res.status == "error" and "nicht gefunden" in res.message
