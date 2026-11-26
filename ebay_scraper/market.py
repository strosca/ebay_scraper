"""Marktpreis-Verlauf je Suchauftrag.

Bei jedem Abruf wird aus den Sofort-Kaufen-Angeboten, die den Vorfilter überstanden haben, der
Median (und das untere Quartil) des Gesamtpreises gespeichert. Daraus ergibt sich für jedes Angebot
eine objektive Einordnung: „−23 % ggü. Median“.

Hinweis: eBay liefert die günstigsten ``max_results`` Treffer – der Median ist also der Median dieser
Auswahl, nicht des gesamten Marktes. Als Vergleich über die Zeit und zwischen Angeboten taugt er trotzdem.
"""

from __future__ import annotations

from datetime import date
from pathlib import Path
from statistics import median, quantiles
from typing import Any

from .jsonio import read_json, write_json

HISTORY_LIMIT = 180
MIN_SAMPLES = 3


def compute_stats(totals: list[float], unit_values: list[float] | None = None, unit: str | None = None
                  ) -> dict[str, Any] | None:
    values = sorted(v for v in totals if v is not None and v > 0)
    if len(values) < MIN_SAMPLES:
        return None
    entry: dict[str, Any] = {
        "median_eur": round(median(values), 2),
        "p25_eur": round(quantiles(values, n=4)[0], 2) if len(values) >= 4 else values[0],
        "min_eur": values[0],
        "count": len(values),
    }
    units = sorted(v for v in (unit_values or []) if v and v > 0)
    if unit and len(units) >= MIN_SAMPLES:
        entry["unit"] = unit
        entry["unit_median"] = round(median(units), 2)
    return entry


def delta_pct(total: float | None, median_eur: float | None) -> float | None:
    """Abweichung vom Median in Prozent (negativ = günstiger)."""
    if total is None or not median_eur:
        return None
    return round((total - median_eur) / median_eur * 100, 1)


class MarketStore:
    def __init__(self, path: Path):
        self.path = path
        data = read_json(path, default={}) or {}
        self.tasks: dict[str, list[dict[str, Any]]] = data.get("tasks", {}) if isinstance(data, dict) else {}

    def record(self, task_id: str, day: str, entry: dict[str, Any]) -> None:
        hist = [e for e in self.tasks.get(task_id, []) if e.get("date") != day]
        hist.append({"date": day, **entry})
        hist.sort(key=lambda e: e["date"])
        self.tasks[task_id] = hist[-HISTORY_LIMIT:]

    def history(self, task_id: str, *, last: int | None = None) -> list[dict[str, Any]]:
        hist = self.tasks.get(task_id, [])
        return hist[-last:] if last else list(hist)

    def on(self, task_id: str, day: str) -> dict[str, Any] | None:
        """Eintrag des Tages – oder der letzte davor (falls an dem Tag kein Abruf war)."""
        best = None
        for e in self.tasks.get(task_id, []):
            if e["date"] <= day:
                best = e
        return best

    def trend_pct(self, task_id: str, days: int = 30) -> float | None:
        """Veränderung des Medians über ~``days`` Tage in Prozent."""
        hist = self.tasks.get(task_id, [])
        if len(hist) < 2:
            return None
        last = hist[-1]
        try:
            cutoff = date.fromordinal(date.fromisoformat(last["date"]).toordinal() - days).isoformat()
        except ValueError:
            return None
        older = [e for e in hist if e["date"] >= cutoff]
        first = older[0] if older else hist[0]
        if first is last:
            return None
        return delta_pct(last["median_eur"], first["median_eur"])

    def save(self) -> None:
        write_json(self.path, {"version": 1, "tasks": self.tasks})
