"""Suchaufträge: Datenmodell, Validierung und Speicherung in state/tasks.json.

Die Startwerte kommen aus config.yaml (``searches``). Sobald state/tasks.json existiert
(z. B. nach dem ersten Speichern in der Weboberfläche), ist diese Datei maßgeblich.
"""

from __future__ import annotations

import re
import threading
import unicodedata
from dataclasses import asdict, dataclass, field
from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .jsonio import read_json, write_json

if TYPE_CHECKING:
    from .config import Config

VALID_BUYING_OPTIONS = ("FIXED_PRICE", "AUCTION")

# eBay conditionIds je Zustandsgruppe. Sind alle Gruppen gewählt, wird gar nicht gefiltert
# (manche Kategorien haben eigene Zustände); "defekt" (7000) fliegt dann im Vorfilter raus.
CONDITION_IDS: dict[str, list[int]] = {
    "new": [1000, 1500, 1750],
    "refurbished": [2000, 2010, 2020, 2030, 2500],
    "used": [2750, 3000, 4000, 5000, 6000],
}
CONDITION_LABELS = {"new": "Neu", "used": "Gebraucht", "refurbished": "Generalüberholt"}

_lock = threading.Lock()


class TaskError(ValueError):
    """Ungültiger Suchauftrag; ``errors`` enthält Feld -> Meldung."""

    def __init__(self, errors: dict[str, str]):
        super().__init__("; ".join(f"{k}: {v}" for k, v in errors.items()))
        self.errors = errors


@dataclass
class SearchSpec:
    id: str
    label: str
    queries: list[str]
    category_ids: list[str] = field(default_factory=list)
    category_names: list[str] = field(default_factory=list)
    profile: str = "allgemein"
    buying_options: list[str] = field(default_factory=lambda: ["FIXED_PRICE", "AUCTION"])
    auction_ends_within_hours: float = 24
    price_min_eur: float | None = None
    price_max_eur: float | None = None
    conditions: list[str] = field(default_factory=lambda: ["new", "used", "refurbished"])
    ends_on: str | None = None       # letzter Suchtag (ISO-Datum) oder None
    pickup_radius_km: int | None = None  # nur Abholung im Umkreis (km um die PLZ) – None = Versand
    max_results: int = 100
    detail_candidates: int = 10
    enabled: bool = True
    require_known_brand: bool = True
    extra_excludes: list[str] = field(default_factory=list)
    notes: str = ""

    def is_expired(self, today: date | None = None) -> bool:
        if not self.ends_on:
            return False
        try:
            return (today or date.today()) > date.fromisoformat(self.ends_on)
        except ValueError:
            return False

    def is_active(self, today: date | None = None) -> bool:
        return self.enabled and not self.is_expired(today)

    def category_label(self, idx: int) -> str:
        if idx < len(self.category_names) and self.category_names[idx]:
            return self.category_names[idx]
        return f"Kategorie {self.category_ids[idx]}"

    def estimated_calls(self) -> int:
        """Grobe Schätzung der API-Calls pro Lauf (Suchen + Detailabrufe)."""
        cats = max(1, len(self.category_ids))
        return cats * len(self.queries) * len(self.buying_options) + self.detail_candidates

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


# --------------------------------------------------------------------------- Validierung


def _num(value: Any, name: str, errors: dict[str, str], *, lo: float | None = None,
         hi: float | None = None, integer: bool = False) -> float | int | None:
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    try:
        num = float(str(value).replace(",", ".").replace("€", "").strip())
    except ValueError:
        errors[name] = "Bitte eine Zahl eingeben."
        return None
    if lo is not None and num < lo:
        errors[name] = f"Mindestens {lo:g}."
    elif hi is not None and num > hi:
        errors[name] = f"Höchstens {hi:g}."
    return int(num) if integer else num


def _str_list(value: Any, *, split: str = r"[\n,;]") -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        value = re.split(split, value)
    return [str(v).strip() for v in value if str(v).strip()]


def spec_from_dict(d: dict[str, Any], *, default_id: str | None = None) -> SearchSpec:
    """Baut einen SearchSpec aus YAML/JSON/Formular-Daten und prüft alle Felder."""
    errors: dict[str, str] = {}
    label = str(d.get("label") or "").strip()
    queries = _str_list(d.get("queries") if d.get("queries") is not None else d.get("query"))
    if not queries:
        errors["queries"] = "Mindestens ein Suchbegriff ist nötig."
    if any(len(q) > 100 for q in queries):
        errors["queries"] = "Suchbegriffe dürfen höchstens 100 Zeichen lang sein."
    if not label:
        label = queries[0] if queries else ""
    if not label:
        errors["label"] = "Bitte einen Namen vergeben."

    category_ids = _str_list(d.get("category_ids"))
    if any(not c.isdigit() for c in category_ids):
        errors["category_ids"] = "Kategorie-IDs sind Zahlen (z. B. 56083)."
    if len(category_ids) > 5:
        errors["category_ids"] = "Höchstens 5 Kategorien pro Auftrag."
    names = _str_list(d.get("category_names"), split=r"\n|\|")
    names = (names + [""] * len(category_ids))[: len(category_ids)]

    options = [o.upper() for o in _str_list(d.get("buying_options"))] or ["FIXED_PRICE"]
    if set(options) - set(VALID_BUYING_OPTIONS):
        errors["buying_options"] = "Erlaubt sind FIXED_PRICE und AUCTION."
    conditions = [c.lower() for c in _str_list(d.get("conditions"))] or list(CONDITION_IDS)
    if set(conditions) - set(CONDITION_IDS):
        errors["conditions"] = "Erlaubt sind new, used, refurbished."

    pmin = _num(d.get("price_min_eur", d.get("api_price_floor_eur")), "price_min_eur", errors, lo=0)
    pmax = _num(d.get("price_max_eur"), "price_max_eur", errors, lo=0)
    if pmin is not None and pmax is not None and pmax < pmin:
        errors["price_max_eur"] = "„Bis“ muss größer als „von“ sein."
    hours = _num(d.get("auction_ends_within_hours", 24), "auction_ends_within_hours", errors, lo=1, hi=24 * 10)
    max_results = _num(d.get("max_results", 100), "max_results", errors, lo=1, hi=200, integer=True)
    detail = _num(d.get("detail_candidates", 10), "detail_candidates", errors, lo=1, hi=50, integer=True)
    radius = _num(d.get("pickup_radius_km"), "pickup_radius_km", errors, lo=1, hi=500, integer=True)

    ends_on = str(d.get("ends_on") or "").strip() or None
    if ends_on:
        try:
            ends_on = date.fromisoformat(ends_on).isoformat()
        except ValueError:
            errors["ends_on"] = "Datum im Format JJJJ-MM-TT."

    profile = str(d.get("profile") or "allgemein").strip()
    if not re.fullmatch(r"[a-z0-9_-]{1,40}", profile):
        errors["profile"] = "Ungültiges Profil."

    sid = str(d.get("id") or default_id or "").strip()
    if sid and not re.fullmatch(r"[a-z0-9_-]{1,40}", sid):
        errors["id"] = "ID darf nur a–z, 0–9, _ und - enthalten."

    if errors:
        raise TaskError(errors)
    return SearchSpec(
        id=sid or slugify(label),
        label=label[:80],
        queries=queries,
        category_ids=category_ids,
        category_names=[n[:120] for n in names],
        profile=profile,
        buying_options=[o for o in VALID_BUYING_OPTIONS if o in options],
        auction_ends_within_hours=hours if hours is not None else 24,
        price_min_eur=pmin,
        price_max_eur=pmax,
        conditions=[c for c in CONDITION_IDS if c in conditions],
        ends_on=ends_on,
        pickup_radius_km=int(radius) if radius else None,
        max_results=int(max_results if max_results is not None else 100),
        detail_candidates=int(detail if detail is not None else 10),
        enabled=_bool(d.get("enabled", True)),
        require_known_brand=_bool(d.get("require_known_brand", True)),
        extra_excludes=_str_list(d.get("extra_excludes")),
        notes=str(d.get("notes") or "").strip()[:1000],
    )


def _bool(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "on", "ja", "yes")
    return bool(value)


def slugify(text: str) -> str:
    norm = text.lower().replace("ä", "ae").replace("ö", "oe").replace("ü", "ue").replace("ß", "ss")
    norm = unicodedata.normalize("NFKD", norm)
    slug = re.sub(r"[^a-z0-9]+", "_", norm.encode("ascii", "ignore").decode()).strip("_")
    return (slug or "suche")[:40]


def unique_id(base: str, existing: set[str]) -> str:
    if base not in existing:
        return base
    i = 2
    while f"{base[:36]}_{i}" in existing:
        i += 1
    return f"{base[:36]}_{i}"


# --------------------------------------------------------------------------- Speicherung


def tasks_path(config: "Config") -> Path:
    return config.state_dir / "tasks.json"


def load_tasks(config: "Config") -> list[SearchSpec]:
    """Alle Suchaufträge (auch deaktivierte/abgelaufene). Fällt auf config.yaml zurück."""
    data = read_json(tasks_path(config))
    if not isinstance(data, dict) or not isinstance(data.get("tasks"), list):
        return [SearchSpec(**s.to_dict()) for s in config.searches]
    specs: list[SearchSpec] = []
    for raw in data["tasks"]:
        try:
            specs.append(spec_from_dict(raw))
        except TaskError:
            continue  # kaputte Einträge überspringen statt alles zu blockieren
    return specs


def _write(config: "Config", specs: list[SearchSpec]) -> None:
    write_json(tasks_path(config), {"version": 2, "tasks": [s.to_dict() for s in specs]})


def save_tasks(config: "Config", specs: list[SearchSpec]) -> None:
    with _lock:
        _write(config, specs)


def upsert_task(config: "Config", spec: SearchSpec, *, original_id: str | None = None) -> SearchSpec:
    with _lock:
        specs = load_tasks(config)
        key = original_id or spec.id
        others = [s for s in specs if s.id != key]
        if original_id is None:
            spec.id = unique_id(spec.id, {s.id for s in others})
            key = spec.id
        elif spec.id != original_id and spec.id in {s.id for s in others}:
            raise TaskError({"id": "Diese ID ist schon vergeben."})
        result = [spec if s.id == key else s for s in specs]
        if all(s.id != key for s in specs):
            result.append(spec)
        _write(config, result)
        return spec


def delete_task(config: "Config", task_id: str) -> bool:
    with _lock:
        specs = load_tasks(config)
        remaining = [s for s in specs if s.id != task_id]
        if len(remaining) == len(specs):
            return False
        _write(config, remaining)
        return True


def set_enabled(config: "Config", task_id: str, enabled: bool) -> None:
    with _lock:
        specs = load_tasks(config)
        for s in specs:
            if s.id == task_id:
                s.enabled = enabled
        _write(config, specs)
