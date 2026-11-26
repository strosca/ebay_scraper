"""Gesundheitschecks: Läuft alles? Für Statusseite, Warnbanner und den Wächter-Cron (``health --notify``)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Any

from .analyze import find_claude, pending_days
from .config import Config, ConfigError, load_credentials
from .jsonio import read_json
from .tasks import load_tasks

FETCH_MAX_AGE_HOURS = 26
ANALYSIS_DUE_HOUR = 20       # ab dieser Uhrzeit sollte der heutige Tag analysiert sein


@dataclass
class Check:
    key: str
    level: str               # ok | info | warn | bad
    title: str
    detail: str = ""

    @property
    def is_problem(self) -> bool:
        return self.level in ("warn", "bad")


def _parse(ts: Any) -> datetime | None:
    try:
        return datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except ValueError:
        return None


def _ago(dt: datetime, now: datetime) -> str:
    hours = (now - dt).total_seconds() / 3600
    if hours < 1:
        return "vor weniger als 1 Std."
    if hours < 48:
        return f"vor {int(hours)} Std."
    return f"vor {int(hours // 24)} Tagen"


def run_checks(config: Config, *, now: datetime | None = None, demo: bool = False) -> list[Check]:
    now = now or datetime.now(timezone.utc)
    local_now = now.astimezone()
    today = local_now.date().isoformat()
    checks: list[Check] = []

    # Einrichtung
    if not demo:
        try:
            load_credentials(config.root)
            checks.append(Check("credentials", "ok", "eBay-API-Schlüssel vorhanden"))
        except ConfigError:
            checks.append(Check("credentials", "bad", "eBay-API-Schlüssel fehlen", "EBAY_CLIENT_ID/SECRET in .env eintragen"))
        if find_claude(config.analysis.claude_command):
            checks.append(Check("claude", "ok", "Claude-CLI gefunden"))
        else:
            checks.append(Check("claude", "warn", "Claude-CLI nicht gefunden",
                                f"„{config.analysis.claude_command}“ ist nicht installiert oder nicht im PATH"))
    if config.zip_is_placeholder:
        checks.append(Check("zip", "warn", "PLZ nicht gesetzt", "location.zip in config.yaml – sonst ungenaue Versandkosten"))

    tasks = load_tasks(config)
    active = [t for t in tasks if t.is_active()]
    expired = [t for t in tasks if t.enabled and t.is_expired()]
    if not active:
        checks.append(Check("tasks", "warn", "Kein aktiver Suchauftrag", "Unter „Suchen“ einen Auftrag anlegen oder verlängern"))
    else:
        detail = f"{len(expired)} abgelaufen" if expired else ""
        checks.append(Check("tasks", "ok", f"{len(active)} aktive Suchaufträge", detail))

    # Abruf
    run = read_json(config.cache_dir / "last_run.json", default=None) or {}
    finished = _parse(run.get("finished_at"))
    if not run:
        checks.append(Check("fetch", "info", "Noch kein Abruf", "Läuft täglich um 18:00"))
    elif run.get("status") == "error":
        checks.append(Check("fetch", "bad", "Letzter Abruf fehlgeschlagen",
                            f"{run.get('message', '')} ({_ago(finished, now) if finished else '?'})"))
    elif finished and (now - finished).total_seconds() > FETCH_MAX_AGE_HOURS * 3600:
        checks.append(Check("fetch", "warn", "Kein aktueller Abruf",
                            f"letzter erfolgreicher Abruf {_ago(finished, now)} – läuft der Cron-Job?"))
    else:
        checks.append(Check("fetch", "ok", "Abruf in Ordnung",
                            f"{_ago(finished, now) if finished else ''}: {run.get('candidates', 0)} Kandidaten, "
                            f"{run.get('api_calls', 0)} API-Calls"))

    # Analyse
    ana = read_json(config.cache_dir / "last_analysis.json", default=None) or {}
    pend = pending_days(config)
    overdue = [d for d in pend if d < today or (d == today and local_now.hour >= ANALYSIS_DUE_HOUR)]
    if ana.get("status") == "error":
        checks.append(Check("analysis", "bad", "Letzte KI-Analyse fehlgeschlagen", str(ana.get("message", ""))[:300]))
    elif overdue:
        checks.append(Check("analysis", "warn", f"{len(overdue)} Tag(e) noch nicht analysiert", ", ".join(overdue)))
    elif ana.get("status") == "ok":
        fin = _parse(ana.get("finished_at"))
        checks.append(Check("analysis", "ok", "KI-Analyse in Ordnung",
                            f"{_ago(fin, now) if fin else ''}: {', '.join(ana.get('days_ok') or [])}"))
    elif pend:
        checks.append(Check("analysis", "info", "Analyse steht an", ", ".join(pend)))
    else:
        checks.append(Check("analysis", "info", "Noch keine Analyse"))

    # API-Budget
    usage = read_json(config.cache_dir / "api_usage.json", default={}) or {}
    if usage.get("date") == date.today().isoformat():
        calls = int(usage.get("api_calls", 0))
        if calls > config.api.daily_call_limit * 0.8:
            checks.append(Check("budget", "warn", "API-Tagesbudget fast aufgebraucht",
                                f"{calls} von {config.api.daily_call_limit} Calls"))
    return checks


def problems(checks: list[Check]) -> list[Check]:
    order = {"bad": 0, "warn": 1}
    return sorted((c for c in checks if c.is_problem), key=lambda c: order[c.level])
