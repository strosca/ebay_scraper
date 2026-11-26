"""Lädt config.yaml und die Zugangsdaten aus .env."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml
from dotenv import load_dotenv

from .tasks import SearchSpec, TaskError, spec_from_dict

REPO_ROOT = Path(__file__).resolve().parent.parent
PLACEHOLDER_ZIP = "00000"
DEFAULT_PROFILE = "allgemein"


class ConfigError(Exception):
    """Fehler in config.yaml oder .env – Nachricht ist für Menschen gedacht."""


@dataclass(frozen=True)
class ApiSettings:
    environment: str
    marketplace_id: str
    accept_language: str
    timeout_seconds: float
    max_retries: int
    backoff_base_seconds: float
    daily_call_limit: int
    daily_call_reserve: int
    daily_token_limit: int

    @property
    def base_url(self) -> str:
        if self.environment == "sandbox":
            return "https://api.sandbox.ebay.com"
        return "https://api.ebay.com"


@dataclass(frozen=True)
class ExcludeRule:
    reason: str
    pattern: re.Pattern[str]
    unless: re.Pattern[str] | None = None


@dataclass(frozen=True)
class Profile:
    """Filterprofil: Ausschlussregeln + optionale Spezialprüfungen (z. B. Kapazität bei Festplatten)."""

    name: str
    label: str
    description: str = ""
    exclude_rules: list[ExcludeRule] = field(default_factory=list)
    brands: dict[str, re.Pattern[str]] = field(default_factory=dict)
    capacity_check: bool = False
    min_price_per_capacity: dict[float, float] = field(default_factory=dict)
    unit: str | None = None          # z. B. "TB" -> Preis je Einheit (€/TB)


@dataclass(frozen=True)
class PrefilterSettings:
    cheap_ratio: float               # Sofort-Kaufen unter X × Median gilt als Fake-Verdacht
    cheap_min_results: int           # erst ab so vielen Treffern
    profiles: dict[str, Profile]

    def profile(self, name: str | None) -> Profile:
        return self.profiles.get(name or DEFAULT_PROFILE) or self.profiles.get(DEFAULT_PROFILE) or Profile(
            DEFAULT_PROFILE, "Allgemein")


@dataclass(frozen=True)
class OutputSettings:
    images_per_item: int
    image_max_side_px: int
    image_jpeg_quality: int


@dataclass(frozen=True)
class RankingSettings:
    max_entries_per_task: int


@dataclass(frozen=True)
class AnalysisSettings:
    """Lokale KI-Analyse über die Claude-Code-CLI (Headless, Abo-Login – kein API-Key)."""

    claude_command: str
    model: str | None
    timeout_minutes: int
    prompt_file: str


@dataclass(frozen=True)
class NotifySettings:
    ntfy_url: str | None        # z. B. https://ntfy.sh/mein-geheimes-topic – None = aus
    on_success: bool            # auch bei Erfolg die Top-Deals schicken


@dataclass(frozen=True)
class RetentionSettings:
    result_images_days: int
    inbox_days: int


@dataclass(frozen=True)
class WebSettings:
    host: str
    port: int


@dataclass(frozen=True)
class Config:
    root: Path
    country: str
    zip_code: str
    api: ApiSettings
    searches: list[SearchSpec]
    prefilter: PrefilterSettings
    output: OutputSettings
    ranking: RankingSettings
    retention: RetentionSettings
    web: WebSettings
    analysis: AnalysisSettings
    notify: NotifySettings
    raw: dict[str, Any] = field(repr=False, default_factory=dict)

    @property
    def inbox_dir(self) -> Path:
        return self.root / "inbox"

    @property
    def state_dir(self) -> Path:
        return self.root / "state"

    @property
    def gems_dir(self) -> Path:
        return self.root / "gems"

    @property
    def rejected_dir(self) -> Path:
        return self.root / "rejected"

    @property
    def logs_dir(self) -> Path:
        return self.root / "logs"

    @property
    def cache_dir(self) -> Path:
        """Lokale Laufzeitdaten (Token-Cache, API-Zähler) – nicht im Git."""
        return self.root / ".cache"

    @property
    def zip_is_placeholder(self) -> bool:
        return self.zip_code in ("", PLACEHOLDER_ZIP)


@dataclass(frozen=True)
class Credentials:
    client_id: str
    client_secret: str

    def __repr__(self) -> str:  # niemals Geheimnisse in Logs/Tracebacks
        return f"Credentials(client_id=<{len(self.client_id)} Zeichen>, client_secret=<verborgen>)"

    __str__ = __repr__


# --------------------------------------------------------------------------- Laden


def _compile(regex: str, where: str) -> re.Pattern[str]:
    try:
        return re.compile(regex, re.IGNORECASE)
    except re.error as exc:
        raise ConfigError(f"config.yaml: ungültiger Regex in {where}: {exc}") from exc


def _parse_search(raw: dict[str, Any], idx: int) -> SearchSpec:
    try:
        return spec_from_dict(raw)
    except TaskError as exc:
        raise ConfigError(f"config.yaml: searches[{idx}]: {exc}") from exc


def _parse_rules(raw: dict[str, Any], where: str) -> list[ExcludeRule]:
    rules: list[ExcludeRule] = []
    for reason, spec in (raw or {}).items():
        w = f"{where}.{reason}"
        if isinstance(spec, str):
            rules.append(ExcludeRule(reason, _compile(spec, w)))
        elif isinstance(spec, dict) and "pattern" in spec:
            unless = spec.get("unless")
            rules.append(ExcludeRule(reason, _compile(spec["pattern"], w),
                                     _compile(unless, w + ".unless") if unless else None))
        else:
            raise ConfigError(f"config.yaml: {w} muss String oder {{pattern, unless}} sein.")
    return rules


def _parse_profiles(raw: dict[str, Any]) -> dict[str, Profile]:
    """Profile mit Vererbung über ``extends`` (Regeln werden angehängt, Rest überschrieben)."""
    resolved: dict[str, Profile] = {}

    def build(name: str, chain: tuple[str, ...] = ()) -> Profile:
        if name in resolved:
            return resolved[name]
        if name in chain:
            raise ConfigError(f"config.yaml: Profil-Vererbung im Kreis: {' -> '.join(chain + (name,))}")
        spec = raw.get(name)
        if not isinstance(spec, dict):
            raise ConfigError(f"config.yaml: Profil '{name}' fehlt oder ist kein Abschnitt.")
        base = build(spec["extends"], chain + (name,)) if spec.get("extends") else None
        where = f"profiles.{name}"
        brands = dict(base.brands) if base else {}
        brands.update({b: _compile(r, f"{where}.brands.{b}") for b, r in (spec.get("brands") or {}).items()})
        mins = dict(base.min_price_per_capacity) if base else {}
        mins.update({float(k): float(v) for k, v in (spec.get("min_price_per_capacity") or {}).items()})
        prof = Profile(
            name=name,
            label=str(spec.get("label", name)),
            description=str(spec.get("description", "")),
            exclude_rules=(list(base.exclude_rules) if base else []) + _parse_rules(spec.get("exclude_patterns") or {},
                                                                                   f"{where}.exclude_patterns"),
            brands=brands,
            capacity_check=bool(spec.get("capacity_check", base.capacity_check if base else False)),
            min_price_per_capacity=mins,
            unit=spec.get("unit", base.unit if base else None),
        )
        resolved[name] = prof
        return prof

    for name in raw:
        build(name)
    if DEFAULT_PROFILE not in resolved:
        resolved[DEFAULT_PROFILE] = Profile(DEFAULT_PROFILE, "Allgemein")
    return resolved


def load_config(path: Path | None = None) -> Config:
    path = path or Path(os.environ.get("EBAY_SCRAPER_CONFIG", REPO_ROOT / "config.yaml"))
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except FileNotFoundError as exc:
        raise ConfigError(f"Konfigurationsdatei nicht gefunden: {path}") from exc
    except yaml.YAMLError as exc:
        raise ConfigError(f"config.yaml ist kein gültiges YAML: {exc}") from exc

    loc = raw.get("location") or {}
    api = raw.get("api") or {}
    env = str(api.get("environment", "production")).lower()
    if env not in ("production", "sandbox"):
        raise ConfigError("config.yaml: api.environment muss 'production' oder 'sandbox' sein.")

    searches = [_parse_search(s, i) for i, s in enumerate(raw.get("searches") or [])]
    ids = [s.id for s in searches]
    if len(ids) != len(set(ids)):
        raise ConfigError("config.yaml: Such-IDs müssen eindeutig sein.")

    pre = raw.get("prefilter") or {}
    profiles = _parse_profiles(raw.get("profiles") or {})
    for s in searches:
        if s.profile not in profiles:
            raise ConfigError(f"config.yaml: Suche '{s.id}' nutzt unbekanntes Profil '{s.profile}'.")

    out = raw.get("output") or {}
    ret = raw.get("retention") or {}
    web = raw.get("web") or {}
    rank = raw.get("ranking") or {}
    ana = raw.get("analysis") or {}
    ntf = raw.get("notify") or {}
    return Config(
        root=path.resolve().parent,
        country=str(loc.get("country", "DE")),
        zip_code=str(loc.get("zip", "")).strip(),
        api=ApiSettings(
            environment=env,
            marketplace_id=str(api.get("marketplace_id", "EBAY_DE")),
            accept_language=str(api.get("accept_language", "de-DE")),
            timeout_seconds=float(api.get("timeout_seconds", 20)),
            max_retries=int(api.get("max_retries", 4)),
            backoff_base_seconds=float(api.get("backoff_base_seconds", 2)),
            daily_call_limit=int(api.get("daily_call_limit", 5000)),
            daily_call_reserve=int(api.get("daily_call_reserve", 250)),
            daily_token_limit=int(api.get("daily_token_limit", 1000)),
        ),
        searches=searches,
        prefilter=PrefilterSettings(
            cheap_ratio=float(pre.get("cheap_ratio", 0.35)),
            cheap_min_results=int(pre.get("cheap_min_results", 8)),
            profiles=profiles,
        ),
        output=OutputSettings(
            images_per_item=int(out.get("images_per_item", 8)),
            image_max_side_px=int(out.get("image_max_side_px", 1600)),
            image_jpeg_quality=int(out.get("image_jpeg_quality", 80)),
        ),
        ranking=RankingSettings(max_entries_per_task=int(rank.get("max_entries_per_task", 25))),
        retention=RetentionSettings(
            result_images_days=int(ret.get("result_images_days", 14)),
            inbox_days=int(ret.get("inbox_days", 3)),
        ),
        web=WebSettings(host=str(web.get("host", "0.0.0.0")), port=int(web.get("port", 8094))),
        analysis=AnalysisSettings(
            claude_command=str(ana.get("claude_command") or "claude"),
            model=(str(ana["model"]) if ana.get("model") else None),
            timeout_minutes=int(ana.get("timeout_minutes", 60)),
            prompt_file=str(ana.get("prompt_file") or "prompts/analyse.md"),
        ),
        notify=NotifySettings(
            ntfy_url=(str(ntf["ntfy_url"]).strip() if ntf.get("ntfy_url") else None),
            on_success=bool(ntf.get("on_success", False)),
        ),
        raw=raw,
    )


def load_credentials(root: Path = REPO_ROOT) -> Credentials:
    """Liest EBAY_CLIENT_ID/EBAY_CLIENT_SECRET aus Umgebung bzw. <root>/.env."""
    load_dotenv(root / ".env", override=False)
    client_id = os.environ.get("EBAY_CLIENT_ID", "").strip()
    client_secret = os.environ.get("EBAY_CLIENT_SECRET", "").strip()
    missing = [n for n, v in (("EBAY_CLIENT_ID", client_id), ("EBAY_CLIENT_SECRET", client_secret)) if not v]
    if missing:
        raise ConfigError(
            f"Zugangsdaten fehlen: {', '.join(missing)}. "
            f"Lege {root / '.env'} an (Vorlage: .env.example) und trage das Production-Keyset ein."
        )
    return Credentials(client_id=client_id, client_secret=client_secret)
